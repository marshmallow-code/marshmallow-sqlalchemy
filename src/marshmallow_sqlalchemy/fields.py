from __future__ import annotations

import warnings
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from marshmallow import ValidationError, fields
from marshmallow.utils import is_iterable_but_not_string
from sqlalchemy import inspect
from sqlalchemy.orm.exc import NoResultFound

if TYPE_CHECKING:
    from sqlalchemy.ext.declarative import DeclarativeMeta
    from sqlalchemy.orm import MapperProperty

    ColumnFieldSpec = fields.Field | type[fields.Field]
    ColumnFieldsInput = Mapping[str, ColumnFieldSpec] | ColumnFieldSpec


class RelatedList(fields.List):
    def get_value(self, obj, attr, accessor=None):
        # Do not call `fields.List`'s get_value as it calls the container's
        # `get_value` if the container has `attribute`.
        # Instead call the `get_value` from the parent of `fields.List`
        # so the special handling is avoided.
        return super(fields.List, self).get_value(obj, attr, accessor=accessor)


class Related(fields.Field):
    """Related data represented by a SQLAlchemy `relationship`. Must be attached
    to a `Schema <marshmallow.Schema>` class whose options includes a SQLAlchemy `model`, such
    as `SQLAlchemySchema <marshmallow_sqlalchemy.SQLAlchemySchema>`.

    :param columns: Optional column names on related model. If not provided,
        the primary key(s) of the related model will be used.
    :param column_fields: Optional marshmallow `Field <marshmallow.fields.Field>`
        instance/class (for a single related column) or mapping of column names to
        `Field` instances/classes used to serialize and deserialize the related
        column value(s).
    """

    default_error_messages = {
        "invalid": "Could not deserialize related value {value!r}; "
        "expected a dictionary with keys {keys!r}"
    }

    def __init__(
        self,
        columns: list[str] | str | None = None,
        column: str | None = None,
        *,
        column_fields: ColumnFieldsInput | None = None,
        **kwargs,
    ):
        if column is not None:
            warnings.warn(
                "`column` parameter is deprecated and will be removed in future releases. "
                "Use `columns` instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            if columns is None:
                columns = column
        super().__init__(**kwargs)
        self.columns: list[str] = ensure_list(columns or [])
        if column_fields is not None and not (
            isinstance(column_fields, Mapping) or _is_field_or_field_cls(column_fields)
        ):
            raise TypeError(
                "`column_fields` must be a marshmallow Field instance, Field class, "
                "or a mapping of column names to Field instances/classes."
            )
        self.column_fields: ColumnFieldsInput | None = column_fields

    @property
    def model(self) -> type[DeclarativeMeta] | None:
        if self.root is None:
            raise RuntimeError("Cannot access model before field is bound to schema.")
        return self.root.opts.model

    @property
    def related_model(self) -> type[DeclarativeMeta]:
        if self.model is None:
            raise RuntimeError(
                "Cannot access related_model if schema does not have a model."
            )
        model_attr = getattr(self.model, cast("str", self.attribute or self.name))
        if hasattr(model_attr, "remote_attr"):  # handle association proxies
            model_attr = model_attr.remote_attr
        return model_attr.property.mapper.class_

    @property
    def related_keys(self):
        if self.columns:
            insp = inspect(self.related_model)
            return [insp.attrs[column] for column in self.columns]
        return get_primary_keys(self.related_model)

    @property
    def session(self):
        return self.root.session

    @property
    def transient(self):
        return self.root.transient

    def _get_column_fields(self) -> dict[str, fields.Field]:
        if self.column_fields is None:
            return {}
        keys = [prop.key for prop in self.related_keys]
        if isinstance(self.column_fields, Mapping):
            unknown = set(self.column_fields) - set(keys)
            if unknown:
                raise ValueError(
                    f"Unknown column(s) in `column_fields`: {sorted(unknown)!r}; "
                    f"expected subset of {keys!r}."
                )
            resolved: dict[str, fields.Field] = {}
            for col_name, field_spec in self.column_fields.items():
                resolved[col_name] = _resolve_field(field_spec)
            return resolved
        if len(keys) != 1:
            raise ValueError(
                "A single field in `column_fields` can only be used when referencing "
                f"a single column; pass a mapping for columns {keys!r}."
            )
        return {keys[0]: _resolve_field(self.column_fields)}

    def _serialize(self, value, attr, obj):
        column_fields = self._get_column_fields()
        ret = {}
        for prop in self.related_keys:
            raw_val = getattr(value, prop.key, None)
            col_field = column_fields.get(prop.key)
            if col_field is not None and raw_val is not None:
                ret[prop.key] = col_field._serialize(raw_val, prop.key, value)
            else:
                ret[prop.key] = raw_val
        return ret if len(ret) > 1 else next(iter(ret.values()))

    def _deserialize(self, value, *args, **kwargs):
        """Deserialize a serialized value to a model instance.

        If the parent schema is transient, create a new (transient) instance.
        Otherwise, attempt to find an existing instance in the database.
        :param value: The value to deserialize.
        """
        is_single = not isinstance(value, dict)
        if is_single:
            if len(self.related_keys) != 1:
                keys = [prop.key for prop in self.related_keys]
                raise self.make_error("invalid", value=value, keys=keys)
            value = {self.related_keys[0].key: value}
        else:
            value = dict(value)

        column_fields = self._get_column_fields()
        if column_fields:
            errors: dict[str, Any] = {}
            for prop in self.related_keys:
                col_field = column_fields.get(prop.key)
                if col_field is not None and prop.key in value:
                    try:
                        value[prop.key] = col_field.deserialize(
                            value[prop.key], attr=prop.key, data=value
                        )
                    except ValidationError as err:
                        if is_single:
                            raise
                        errors[prop.key] = err.messages
            if errors:
                raise ValidationError(errors)

        if self.transient:
            return self.related_model(**value)
        try:
            result = self._get_existing_instance(self.related_model, value)
        except NoResultFound:
            # The related-object DNE in the DB, but we still want to deserialize it
            # ...perhaps we want to add it to the DB later
            return self.related_model(**value)
        return result

    def _get_existing_instance(self, related_model, value):
        """Retrieve the related object from an existing instance in the DB.

        :param related_model: The related model to query
        :param value: The serialized value to mapto an existing instance.
        :raises NoResultFound: if there is no matching record.
        """
        if self.columns:
            result = (
                self.session.query(related_model)
                .filter_by(
                    **{prop.key: value.get(prop.key) for prop in self.related_keys}
                )
                .one()
            )
        else:
            # Use a faster path if the related key is the primary key.
            lookup_values = [value.get(prop.key) for prop in self.related_keys]
            try:
                result = self.session.get(related_model, lookup_values)
            except TypeError as error:
                keys = [prop.key for prop in self.related_keys]
                raise self.make_error("invalid", value=value, keys=keys) from error
            if result is None:
                raise NoResultFound
        return result


class Nested(fields.Nested):
    """Nested field that inherits the session from its parent."""

    def _deserialize(self, *args, **kwargs):
        if hasattr(self.schema, "session"):
            self.schema.session = self.root.session
            self.schema.transient = self.root.transient
        return super()._deserialize(*args, **kwargs)


def get_primary_keys(model: type[DeclarativeMeta]) -> list[MapperProperty]:
    """Get primary key properties for a SQLAlchemy model.

    :param model: SQLAlchemy model class
    """
    mapper = model.__mapper__  # type: ignore[attr-defined]
    return [mapper.get_property_by_column(column) for column in mapper.primary_key]


def ensure_list(value: Any) -> list:
    return list(value) if is_iterable_but_not_string(value) else [value]


def _is_field_or_field_cls(value: Any) -> bool:
    return isinstance(value, fields.Field) or (
        isinstance(value, type) and issubclass(value, fields.Field)
    )


def _resolve_field(field_spec: Any) -> fields.Field:
    if isinstance(field_spec, fields.Field):
        return field_spec
    if isinstance(field_spec, type) and issubclass(field_spec, fields.Field):
        return field_spec()
    raise TypeError(
        "Values in `column_fields` must be marshmallow Field instances or classes."
    )
