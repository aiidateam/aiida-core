###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Data nodes containing a dictionary and its JSON Schema."""

from __future__ import annotations

import typing as t
from collections.abc import Mapping
from copy import deepcopy

import pydantic as pdt

from aiida.common.exceptions import ValidationError
from aiida.common.lang import override
from aiida.orm.implementation.utils import clean_value
from aiida.orm.nodes.data.data import Data
from aiida.orm.pydantic import OrmMetadataField, OrmModel

__all__ = ('TypedDict',)

_JsonObject: t.TypeAlias = 'dict[str, pdt.JsonValue]'
_DRAFT_2020_12 = 'https://json-schema.org/draft/2020-12/schema'


class TypedDict(Data):
    """A dictionary stored together with its JSON Schema Draft 2020-12.

    Both the payload and schema are node attributes and become immutable when
    stored. Schema references can be resolved within the document without
    fetching external resources.
    """

    class ConstructorArgsModel(OrmModel):
        """Required arguments for constructing the node."""

        value: _JsonObject = OrmMetadataField(
            description='The dictionary payload.', orm_to_model=lambda node: t.cast(TypedDict, node).get_dict()
        )
        value_schema: _JsonObject = OrmMetadataField(
            description='The JSON Schema for the payload.',
            orm_to_model=lambda node: t.cast(TypedDict, node).get_schema(),
        )

    class AttributesModel(Data.AttributesModel, ConstructorArgsModel):
        """Attributes persisted by the data node."""

    def __init__(self, value: Mapping[str, object], *, value_schema: Mapping[str, object], **kwargs: t.Any) -> None:
        """Construct and validate a dictionary node.

        :param value: dictionary to store.
        :param value_schema: JSON Schema describing the dictionary.
        :raises aiida.common.exceptions.ValidationError: if the schema or payload is invalid.
        """
        attributes = self._validated_attributes({'value': value, 'value_schema': value_schema})
        super().__init__(**kwargs)  # type: ignore[no-untyped-call]
        self.base.attributes.set_many({'value': attributes.value, 'value_schema': attributes.value_schema})

    def get_dict(self) -> _JsonObject:
        """Return a copy of the dictionary payload."""
        value: _JsonObject = self.base.attributes.get('value')
        return value if self.is_stored else deepcopy(value)

    def get_schema(self) -> _JsonObject:
        """Return a copy of the payload's JSON Schema."""
        schema: _JsonObject = self.base.attributes.get('value_schema')
        return schema if self.is_stored else deepcopy(schema)

    def __getitem__(self, key: str) -> pdt.JsonValue:
        """Return a copy of the value for ``key``, or raise ``KeyError``."""
        return self.get_dict()[key]

    @override
    def _validate(self) -> bool:
        valid = super()._validate()
        self._validated_attributes(self.base.attributes.all)
        return valid

    @classmethod
    def _validated_attributes(cls, attributes: Mapping[str, object]) -> AttributesModel:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
        from jsonschema.exceptions import ValidationError as SchemaValidationError
        from referencing import Registry
        from referencing.exceptions import Unresolvable

        # Node.store validates before the backend normalizes attribute values.
        # Validate what will actually survive that normalization.
        try:
            cleaned = clean_value(attributes)  # type: ignore[no-untyped-call]
            model = cls.AttributesModel.model_validate(cleaned, strict=True)
        except pdt.ValidationError as exception:
            msg = f'invalid typed dictionary attributes: {exception}'
            raise ValidationError(msg) from exception

        dialect = model.value_schema.get('$schema', _DRAFT_2020_12)
        if dialect not in (_DRAFT_2020_12, f'{_DRAFT_2020_12}#'):
            msg = f'unsupported JSON Schema dialect {dialect!r}; expected {_DRAFT_2020_12!r}.'
            raise ValidationError(msg)

        try:
            Draft202012Validator.check_schema(model.value_schema)
            Draft202012Validator(model.value_schema, registry=Registry()).validate(model.value)
        except SchemaError as exception:
            msg = f'invalid value_schema: {exception.message}'
            raise ValidationError(msg) from exception
        except Unresolvable as exception:
            msg = f'unresolvable reference in value_schema: {exception}; external retrieval is disabled.'
            raise ValidationError(msg) from exception
        except SchemaValidationError as exception:
            msg = f'value does not match value_schema at {exception.json_path}: {exception.message}'
            raise ValidationError(msg) from exception

        return model
