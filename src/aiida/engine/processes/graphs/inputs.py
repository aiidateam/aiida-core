###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Adapters between fixed graph declarations and process ports."""

from __future__ import annotations

import typing as t
from collections.abc import Mapping
from dataclasses import replace
from functools import partial

from aiida.common.exceptions import (
    GraphTypeCheckError,
    GraphValidationError,
    MissingGraphInput,
    MissingRequiredInputsError,
)
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.generic.ports import UNSPECIFIED, VALIDATOR_TYPE, Port, call_validator
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    PortDeclaration,
    PortNamespaceDeclaration,
    json_default,
)
from aiida.engine.processes.port_model import _namespace_value
from aiida.engine.processes.ports import InputPort, OutputPort, PortNamespace
from aiida.engine.processes.process_spec import GraphProcessSpec
from aiida.orm.nodes.data.data import Data
from aiida.orm.nodes.data.dict import Dict
from aiida.orm.nodes.data.list import List


def _at(container: t.Any, path: str) -> t.Any:
    """Read a value inside a namespace, or the whole namespace for an empty path."""
    for name in path.split('.') if path else ():
        container = container[name]
    return container


def _drops_none_value(contract: InputPort | PortNamespace | PortDeclaration) -> bool:
    """Report whether an explicit `None` must be dropped for a contract.

    Optionality decides first: any non-required contract drops `None` to
    absent or its default. Required leaves keep `None` only when `NoneType`
    is in the valid types; an unconstrained required leaf keeps `None` and
    validation decides. Namespaces never accept `None` as a value.
    """
    if isinstance(contract, (PortNamespace, PortNamespaceDeclaration)):
        return True
    if not contract.required:
        return True
    types = contract.types if isinstance(contract, LeafPortDeclaration) else contract.valid_type
    if types is None:
        return False
    if isinstance(types, type):
        return types is not type(None)
    return type(None) not in types


def _place(inputs: dict[str, t.Any], path: str, value: t.Any) -> None:
    """Place a leaf or namespace reference without flattening dictionary-valued leaves."""
    *namespaces, name = path.split('.')
    target = inputs
    for namespace in namespaces:
        target = target.setdefault(namespace, {})
        if not isinstance(target, dict):
            msg = f'`{path}` puts an input inside a value rather than a namespace; rename one of them instead.'
            raise GraphValidationError(msg)
    target[name] = value


def _declaration_from_port(
    port: InputPort | OutputPort | PortNamespace, declared: PortDeclaration | None = None
) -> PortDeclaration:
    """Combine annotation details with effective settings, such as call-site type narrowing."""
    if not isinstance(port, PortNamespace):
        return _leaf_port_declaration(
            port, declared if isinstance(declared, LeafPortDeclaration) else LeafPortDeclaration()
        )
    declarations = dict(declared.fields) if isinstance(declared, PortNamespaceDeclaration) else {}
    return PortNamespaceDeclaration(
        fields=tuple(
            (name, _declaration_from_port(child, declarations.get(name)))
            for name, child in port.items()
            if not getattr(child, 'is_metadata', False)
        ),
        required=port.required,
        help=port.help,
    )


def _leaf_port_declaration(port: Port, declared: LeafPortDeclaration = LeafPortDeclaration()) -> LeafPortDeclaration:
    """Reflect the effective port settings, including any call-site type narrowing."""
    kinds = port.valid_type
    return replace(
        declared,
        types=(kinds,) if isinstance(kinds, type) else kinds,
        required=port.required,
        help=port.help,
        default=UNSPECIFIED,
        validator=None,
        mutable=isinstance(port, InputPort) and port.mutable,
    )


def _collection_member_error(value: object, element: PortDeclaration, path: str) -> str | None:
    """Validate typed members, including those inside an ORM wrapper for a native collection."""
    if isinstance(value, List):
        value = value.get_list()
    elif isinstance(value, Dict):
        value = value.get_dict()
    members: t.Iterable[tuple[object, object]]
    mapping = isinstance(value, dict)
    if isinstance(value, dict):
        members = value.items()
    elif isinstance(value, list):
        members = enumerate(value)
    else:
        # The port checks the outer type, including whether None is legal.
        return None
    for key, member in members:
        if mapping and type(key) is not str:
            return f'{path}: expected plain string keys, got {type(key).__name__}'
        if error := _member_error(member, element, f'{path}[{key!r}]'):
            return error
    return None


def _member_error(value: object, declaration: PortDeclaration, path: str) -> str | None:
    """Find the first value that does not match an element declaration."""
    if isinstance(declaration, PortNamespaceDeclaration):
        if not isinstance(value, Mapping):
            return f'{path}: expected a namespace mapping, got {type(value).__name__}'
        for name, child in declaration.fields:
            child_path = f'{path}.{name}'
            if name not in value:
                if child.required:
                    return f'{child_path}: required member is missing'
            elif error := _member_error(value[name], child, child_path):
                return error
        return None
    if declaration.types and not any(
        isinstance(value, kind) if issubclass(kind, Data) else type(value) is kind for kind in declaration.types
    ):
        expected = ' or '.join(kind.__name__ for kind in declaration.types)
        return f'{path}: expected {expected}, got {type(value).__name__}'
    return _collection_member_error(value, declaration.element, path) if declaration.element is not None else None


def _validate_collection_port(value: object, port: Port, *, element: PortDeclaration) -> str | None:
    """Check members after the port validates the outer value type."""
    return _collection_member_error(value, element, port.name)


def _validate_port(value: object, port: Port, *, validators: tuple[VALIDATOR_TYPE, ...]) -> str | None:
    """Run validators in order and report the first rejection."""
    for validator in validators:
        if (error := call_validator(validator, value, port)) is not None:
            return error
    return None


def _configure_port_validation(port: Port, declaration: PortDeclaration) -> None:
    """Add member and user validation without replacing existing checks."""
    validators: list[VALIDATOR_TYPE] = []
    if isinstance(declaration, LeafPortDeclaration) and declaration.element is not None:
        validators.append(partial(_validate_collection_port, element=declaration.element))
    if declaration.validator is not None:
        try:
            validator = get_object_loader().load_object(declaration.validator)
        except ImportError as exception:
            msg = f'cannot load port validator `{declaration.validator}` for `{port.name}`.'
            raise GraphTypeCheckError(msg) from exception
        if not callable(validator):
            msg = f'port validator `{declaration.validator}` for `{port.name}` is not callable.'
            raise GraphTypeCheckError(msg)
        validators.append(validator)
    if validators:
        if port.validator is not None:
            validators.insert(0, port.validator)
        port.validator = partial(_validate_port, validators=tuple(validators))


def _bind_port_validation(port: Port, declaration: PortDeclaration) -> None:
    """Install validation on the ordinary ports that receive the actual values."""
    if isinstance(port, PortNamespace):
        assert isinstance(declaration, PortNamespaceDeclaration)
        for name, child in declaration.fields:
            _bind_port_validation(port[name], child)
    elif isinstance(declaration, PortNamespaceDeclaration):
        msg = f'port `{port.name}` is a leaf but its annotation declares a namespace.'
        raise GraphTypeCheckError(msg)
    _configure_port_validation(port, declaration)


class TaskProcessSpec(GraphProcessSpec):
    """Keep annotation contracts alongside the ordinary process ports."""

    def __init__(self) -> None:
        super().__init__()
        self._input_contracts: dict[str, PortDeclaration] = {}
        self._output_contracts: dict[str, PortDeclaration] = {}

    def bind_input(self, name: str, declaration: PortDeclaration) -> None:
        """Record the input contract and configure its port validation."""
        _bind_port_validation(self.inputs[name], declaration)
        self._input_contracts[name] = declaration

    def bind_output(self, declaration: PortDeclaration, *, name: str | None = None) -> None:
        """Record a named output or a namespace of structured outputs."""
        if name is not None:
            _bind_port_validation(self.outputs[name], declaration)
            self._output_contracts[name] = declaration
        else:
            assert isinstance(declaration, PortNamespaceDeclaration)
            _bind_port_validation(self.outputs, declaration)
            self._output_contracts.update(declaration.fields)

    @property
    def input_contract(self) -> PortNamespaceDeclaration:
        """Return the annotated contract independently of runtime validators."""
        return PortNamespaceDeclaration(fields=tuple(self._input_contracts.items()))

    @property
    def output_contract(self) -> PortNamespaceDeclaration:
        """Return the annotated contract independently of runtime validators."""
        return PortNamespaceDeclaration(fields=tuple(self._output_contracts.items()))


def _port_for_declaration(name: str, declaration: PortDeclaration) -> InputPort | PortNamespace:
    """Rebuild a fixed boundary without mutating any shared process specification."""
    options: dict[str, t.Any] = {'required': declaration.required, 'help': declaration.help}
    if declaration.default is not UNSPECIFIED:
        value = json_default(declaration.default)
        if isinstance(declaration, LeafPortDeclaration):
            options['default'] = partial(json_default, value)
        else:
            options['default'] = value
    if isinstance(declaration, LeafPortDeclaration):
        port = InputPort(name, valid_type=declaration.types, mutable=declaration.mutable, **options)
        _configure_port_validation(port, declaration)
        # The constructor normalizes `valid_type`; restore the declared types.
        port.valid_type = declaration.types
        if not declaration.required and port.valid_type is not None and type(None) not in port.valid_type:
            # An optional leaf carries absent `Result` arms as `None`.
            port.valid_type = (*port.valid_type, type(None))
        return port
    namespace = PortNamespace(name, populate_defaults=declaration.required, **options)
    _configure_port_validation(namespace, declaration)
    for field, child in declaration.fields:
        namespace[field] = _port_for_declaration(field, child)
    return namespace


class _InputResolver:
    """Apply defaults and aggregate missing graph input fields without mutating callers."""

    def __init__(self, identifier: str | None) -> None:
        self.identifier: str | None = identifier
        self.missing: list[MissingGraphInput] = []

    def fill(self, namespace: PortNamespace, given: Mapping[str, t.Any]) -> dict[str, t.Any]:
        """Return filled inputs, raising together all missing required fields.

        Filling applies defaults and checks namespace fields; converting filled
        inputs to runtime values belongs to `PortNamespace.prepare`.
        """
        prepared = self.visit(namespace, given, '')
        if self.missing:
            raise MissingRequiredInputsError(tuple(self.missing))
        return prepared

    def visit(self, port: InputPort | PortNamespace, value: t.Any, path: str) -> t.Any:
        """Fill one port, recording rather than raising missing required fields.

        An explicit `None` means absent unless the contract accepts it: required
        non-nullable `None` drops into the missing aggregation, nullable `None`
        stays a value, and defaulted ports keep the fallback-to-default behavior.
        """
        absent_namespace = False
        missing_before = len(self.missing)
        if value is None and _drops_none_value(port):
            value = UNSPECIFIED
        if value is UNSPECIFIED:
            filled, absent_namespace = self._fill_default(port, path)
            if filled is UNSPECIFIED:
                return UNSPECIFIED
            value = filled
        if not isinstance(port, PortNamespace):
            return value
        value = self._checked_mapping(port, value, path)
        result = dict(value)
        for name, child in sorted(port.items()):
            child_path = f'{path}.{name}' if path else name
            prepared = self.visit(child, value.get(name, UNSPECIFIED), child_path)
            if prepared is not UNSPECIFIED:
                result[name] = prepared
            else:
                result.pop(name, None)
        if absent_namespace and len(self.missing) == missing_before and not result:
            # No child recorded anything, so the absent namespace itself is the missing field.
            self.missing.append(MissingGraphInput(self.identifier, path, port.help, port.required))
        return result

    def _fill_default(self, port: InputPort | PortNamespace, path: str) -> tuple[t.Any, bool]:
        """Return a default value and whether an absent namespace was opened."""
        if port.has_default():
            default = port.default
            if callable(default):
                default = default()
            return json_default(default), False
        if not port.required:
            return UNSPECIFIED, False
        if isinstance(port, PortNamespace) and len(port):
            return {}, True
        self.missing.append(MissingGraphInput(self.identifier, path, port.help, port.required))
        return UNSPECIFIED, False

    def _checked_mapping(self, port: PortNamespace, value: t.Any, path: str) -> Mapping[str, t.Any]:
        """Return namespace values as a mapping, rejecting mistyped and unknown inputs."""
        value = _namespace_value(value)
        if not isinstance(value, Mapping):
            msg = f'graph input `{path}` must be a namespace mapping, not `{type(value).__name__}`.'
            raise GraphValidationError(msg)
        unknown = value.keys() - port.keys()
        if unknown:
            msg = f'unexpected graph inputs under `{path}`: {sorted(unknown)}.'
            raise GraphValidationError(msg)
        return value


def _prepare_graph_inputs(
    namespace: PortNamespace, given: Mapping[str, t.Any], identifier: str | None
) -> dict[str, t.Any]:
    """Fill graph inputs with defaults, aggregating missing fields without mutating callers."""
    return _InputResolver(identifier).fill(namespace, given)
