#
# horus-runtime
# Copyright (C) 2026 Temple Compute
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
"""
Implementation of the AutoRegistry class, which provides a mechanism for
automatically registering subclasses. This allows SDK users to define
new module types (such as artifacts) without needing to manually add the
new type to a central registry.
"""

from abc import ABC
from importlib.metadata import entry_points
from inspect import isabstract
from typing import Annotated, Any, ClassVar, Self, Unpack, final

from pydantic import (
    BaseModel,
    ConfigDict,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    TypeAdapter,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, core_schema

from horus_runtime.i18n import tr as _
from horus_runtime.logging import horus_logger
from horus_runtime.registry.exceptions import (
    BaseRegistryClassEntryPointNotDefinedError,
    DuplicatedRegistryKeyError,
    RegistryKeyAttributeNotDefinedError,
    RegistryKeyIsNoneError,
    RegistryPointExistsError,
    UnknownKeyError,
)
from horus_runtime.registry.providers import PLATFORM_KEYS, PLUGIN_PACKAGES

HORUS_ENTRY_POINT_PREFIX: str = "horus."


_failed_plugins: set[tuple[str, str]] = set()
"""``(entry point group, package)`` of plugins that raised while loading."""


def _unknown_key_message(
    group: str, registry_key: str, key: str, available: list[str]
) -> str:
    """What is missing and, when its provider is known, how to go on."""
    values = {
        "registry_key": registry_key,
        "key": key,
        "available": ", ".join(sorted(available)),
        "package": PLUGIN_PACKAGES.get((group, key)),
    }
    if (group, key) in PLATFORM_KEYS:
        return (
            _(
                "%(registry_key)s '%(key)s' needs Temple Compute OS. "
                "Available here: %(available)s\n"
                "To run on this machine, set it to `{kind: local}`."
            )
            % values
        )
    if (group, values["package"]) in _failed_plugins:
        return (
            _(
                "%(registry_key)s '%(key)s' needs the %(package)s plugin, "
                "which is installed but failed to load. "
                "Available here: %(available)s\n"
                "Run with `--no-tui` to see why."
            )
            % values
        )
    if values["package"]:
        return (
            _(
                "%(registry_key)s '%(key)s' needs the %(package)s plugin. "
                "Available here: %(available)s\n"
                "Run `pip install %(package)s`, or "
                "`pip install 'horus-runtime[all]'` for every plugin."
            )
            % values
        )
    return (
        _("unknown %(registry_key)s '%(key)s'. Available here: %(available)s")
        % values
    )


class AutoRegistry(BaseModel, ABC):
    """
    Base class for automatically registering subclasses in a per-hierarchy
    registry. Subclasses are registered by their ``registry_key`` field value
    when they are defined, and can be looked up and instantiated by key at
    runtime.

    Usage
    -----
    Define a root registry class by passing ``entry_point="entry_point"``
    in the class definition. This marks the class as the top of a registry
    hierarchy and initialises an empty registry dict for it::

        class BaseArtifact(AutoRegistry, entry_point="artifact"):
            registry_key: ClassVar[str] = "type"
            type: str

    Concrete subclasses are then registered automatically when defined::

        class S3Artifact(BaseArtifact):
            type: str = "s3"
            bucket: str

    When a ``BaseArtifact`` field is used in a Pydantic model, incoming dicts
    are dispatched to the correct concrete class transparently::

        class MyWorkflow(BaseModel):
            artifact: BaseArtifact  # dispatches to S3Artifact, etc.
    """

    registry: ClassVar[dict[str, type[Self]]]
    """
    A class variable that holds the registry of concrete subclasses, keyed by
    the value of the field named by ``registry_key``. Each root registry class
    gets its own independent registry dict, initialised in
    ``__init_subclass__`` when ``entry_point="something"``.
    """

    registry_key: ClassVar[str]
    """
    The name of the field whose value is used as the registry key when
    registering and looking up subclasses. Must be defined on every root
    registry class (e.g. ``registry_key = "type"``).
    """

    add_to_registry: ClassVar[bool] = True
    """
    Controls whether this class should be added to the registry when defined.
    Set to ``False`` on intermediate abstract base classes that should not be
    instantiated directly. Abstract classes (those with unimplemented abstract
    methods) are always excluded regardless of this flag.
    """

    _registry_roots: ClassVar[dict[type["AutoRegistry"], str]] = {}
    """
    Internal dict of classes that were declared with
    ``entry_point="something"``.
    The keys are the root classes, and the values are their corresponding
    entry point groups. Used by ``__get_pydantic_core_schema__`` to decide
    whether to intercept validation and dispatch to a concrete subclass, or
    to delegate to the default Pydantic schema generation for the class.
    """

    def __init_subclass__(
        cls: type[Self],
        entry_point: str | None = None,
        **kwargs: Unpack[ConfigDict],
    ) -> None:
        """
        Called automatically when a subclass is defined.

        If ``entry_point`` is provided, the class is marked as a dispatch
        root and given its own empty registry. Otherwise the subclass is
        validated and registered in the nearest root registry it belongs to.

        Parameters
        ----------
        entry_point:
            Pass a string when defining a new top-level registry hierarchy,
            this value will be used to load the entry point group for that
            hierarchy in ``init_registry()``, adding the horus. prefix (e.g.
            ``class BaseArtifact(AutoRegistry, entry_point="artifact")``).
            Artifact plugins will load then from the ``horus.artifact`` entry
            point group. Root classes are not registered in any registry
            themselves.
        """
        super().__init_subclass__(**kwargs)

        # Parameterized generic aliases (e.g. JSONArtifact[str]) are created
        # by Pydantic's generic machinery at parameterization time. Their name
        # always contains "[". Skip them entirely, the origin class is already
        # registered and carries the correct discriminator value.
        if "[" in cls.__name__:
            return

        # Prefix the entry_point with "horus."
        prefixed_entry_point: str | None = (
            (HORUS_ENTRY_POINT_PREFIX + entry_point) if entry_point else None
        )

        if prefixed_entry_point:
            # Verify the point does not exist already
            if prefixed_entry_point in AutoRegistry._registry_roots.values():
                raise RegistryPointExistsError(
                    _(
                        "%(entry_point)s already exists in the registry. "
                        "Entry points must be unique."
                    )
                    % {"entry_point": prefixed_entry_point}
                )

            # Mark as a dispatch root and give it a fresh registry. Root
            # classes are not themselves registered as concrete
            # implementations.
            AutoRegistry._registry_roots[cls] = prefixed_entry_point
            cls.registry = {}

        # If the developer did NOT specify an entry_point, and the class
        # does NOT have a registry, means the dev forgot to add the
        # entry_point into this new registry class.
        if not prefixed_entry_point and not hasattr(cls, "registry"):
            raise BaseRegistryClassEntryPointNotDefinedError(
                _(
                    "%(cls)s tried to register without specifying a "
                    "'entry_point'. Make sure all base classes that "
                    "inherit from AutoRegistry define an entry_point."
                )
                % {"cls": cls.__name__}
            )

        # Abstract classes and opted-out classes are never registered as
        # concrete implementations.
        if isabstract(cls) or not cls.add_to_registry:
            # Debug log to indicate that this class is being
            # skipped for registration.
            horus_logger.log.debug(
                _(
                    "%(cls_name)s is abstract or opted-out, "
                    "skipping registration. "
                    "Concrete subclasses will still be registered if they "
                    "inherit from AutoRegistry."
                )
                % {"cls_name": cls.__name__}
            )
            return

        # Every concrete subclass must declare a 'registry_key' class variable
        # so we know which field to read the discriminator value from.
        if not hasattr(cls, "registry_key"):
            raise RegistryKeyAttributeNotDefinedError(
                _(
                    "%(cls)s must define a class property named 'registry_key'"
                    " with a non-empty value to allow the auto-registration"
                    " mechanism to register subclasses in the corresponding"
                    " registry."
                )
                % {"cls": cls.__name__}
            )

        # The field named by 'registry_key' must carry a non-empty value on
        # the concrete class so the discriminator lookup works at runtime.
        key_value: str | None = getattr(cls, cls.registry_key, None)
        if not key_value:
            raise RegistryKeyIsNoneError(
                _(
                    "%(cls)s must define a class property named '%(key)s' with"
                    " a non-empty value to be registered in the corresponding"
                    " registry."
                )
                % {"cls": cls.__name__, "key": cls.registry_key}
            )

        # Check for duplicate registry keys to avoid silent overwriting of
        # existing entries.
        if key_value in cls.registry:
            raise DuplicatedRegistryKeyError(
                _(
                    "Duplicate registry key '%(key_value)s' "
                    "for %(cls)s and %(cls_key)s"
                )
                % {
                    "key_value": key_value,
                    "cls": cls.__name__,
                    "cls_key": cls.registry[key_value].__name__,
                }
            )

        # Register the concrete subclass under its discriminator value.
        cls.registry[key_value] = cls

    @final
    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        """
        Intercept validation of registry root classes to dispatch to the
        correct concrete subclass based on the discriminator field. If the
        class being validated is not a registry root, delegate to the default
        Pydantic schema generation.
        """
        origin = (
            getattr(cls, "__pydantic_generic_metadata__", {}).get("origin")
            or cls
        )

        if origin not in origin._registry_roots:  # noqa: SLF001
            return handler(source_type)

        def validate(data: object) -> object:
            if isinstance(data, origin):
                return data
            if not isinstance(data, dict):
                raise TypeError(
                    _("Expected dict or %(origin)s, got %(type)s")
                    % {"origin": origin.__name__, "type": type(data)}
                )
            discriminator = data.get(origin.registry_key)
            if (
                not discriminator
                and "ref" in data
                and origin._registry_roots[origin] == "horus.target"  # noqa: SLF001
            ):
                # A `{ref: name}` outside a workflow: only a workflow's
                # `targets:` map can resolve it.
                raise ValueError(
                    _(
                        "Target reference '%(ref)s' can only be resolved "
                        "inside a workflow that declares targets:"
                    )
                    % {"ref": data["ref"]}
                )
            if not discriminator:
                raise ValueError(
                    _("Missing '%(registry_key)s' discriminator in data")
                    % {"registry_key": origin.registry_key}
                )
            target_origin = origin.registry.get(discriminator)
            if target_origin is None:
                raise UnknownKeyError(
                    _unknown_key_message(
                        origin._registry_roots[origin],  # noqa: SLF001
                        origin.registry_key,
                        discriminator,
                        list(origin.registry),
                    )
                )
            return target_origin.__pydantic_validator__.validate_python(data)

        def _serialize(value: object, info: Any) -> object:
            # Delegate to the concrete class's own serializer
            if isinstance(value, BaseModel):
                mode = getattr(info, "mode", "python")
                return value.__pydantic_serializer__.to_python(
                    value, mode=mode, context=getattr(info, "context", None)
                )
            return value

        # 2. Tell Pydantic to use the base class field schema for OpenAPI.
        # We cannot call handler(source_type) here because that re-enters
        # __get_pydantic_core_schema__ for the same root class, returning the
        # plain_schema we are building (circular).
        #
        # The `json_handler` supplied to pydantic_js_functions is a low-level
        # CallNextHandler that dispatches via generate_for_schema_type and does
        # NOT go through generate_inner.  That means it bypasses
        # pydantic_js_functions detection on nested schemas, so we must avoid
        # passing any AutoRegistry plain-validator core schema through it.
        #
        # Strategy:
        #  * For fields whose annotation is (or contains) an AutoRegistry root,
        #    emit a generic {"type":"object","additionalProperties":true} so we
        #    never hand the plain-validator schema to json_handler.
        #  * For all other fields, delegate to json_handler via TypeAdapter so
        #    that $defs (enums, regular models …) are registered in the outer
        #    generator's context rather than in an isolated scope.
        def _contains_registry_root(ann: Any) -> bool:
            base = getattr(ann, "__origin__", None) or ann
            if isinstance(base, type) and base in AutoRegistry._registry_roots:
                return True
            return any(
                _contains_registry_root(arg)
                for arg in getattr(ann, "__args__", ())
            )

        def _json_schema_fn(
            _schema: CoreSchema, json_handler: GetJsonSchemaHandler
        ) -> JsonSchemaValue:
            properties: dict[str, JsonSchemaValue] = {}
            required: list[str] = []

            for name, fi in origin.model_fields.items():
                annotation: Any = (
                    fi.annotation if fi.annotation is not None else Any
                )
                # Re-attach FieldInfo metadata (min_length, max_length,
                # ge, le, pattern, …) so constraints survive schema gen.
                if fi.metadata:
                    annotation = Annotated[annotation, *fi.metadata]
                if _contains_registry_root(annotation):
                    # Cannot use json_handler here because it is a low-level
                    # CallNextHandler that bypasses pydantic_js_functions on
                    # no_info_plain_validator_function schemas, so
                    # _json_schema_fn would never be invoked for nested
                    # registry roots. TypeAdapter.json_schema() traverses the
                    # full pipeline and correctly calls _json_schema_fn for
                    # each AutoRegistry root, emitting the base-class fields
                    # instead of a blank object.
                    field_json: JsonSchemaValue = TypeAdapter(
                        annotation
                    ).json_schema()
                else:
                    field_json = json_handler(
                        TypeAdapter(annotation).core_schema
                    )
                # E.g. a task's `target`, widened to accept `{ref}`.
                if callable(fi.json_schema_extra):
                    field_json = dict(field_json)
                    fi.json_schema_extra(field_json)
                if fi.title:
                    field_json = {**field_json, "title": fi.title}
                if fi.description:
                    field_json = {**field_json, "description": fi.description}
                properties[name] = field_json
                if fi.is_required():
                    required.append(name)

            json_schema: JsonSchemaValue = {
                "type": "object",
                "title": origin.__name__,
                "properties": properties,
            }
            if required:
                json_schema["required"] = required
            # Signal to OpenAPI clients that subclass fields are valid too
            json_schema["additionalProperties"] = True
            return json_schema

        plain_schema = core_schema.no_info_plain_validator_function(validate)
        plain_schema["serialization"] = (
            core_schema.plain_serializer_function_ser_schema(
                _serialize,
                info_arg=True,
                return_schema=core_schema.any_schema(),
            )
        )
        # 3. Attach the metadata to intercept OpenAPI generation
        plain_schema["metadata"] = {"pydantic_js_functions": [_json_schema_fn]}
        return plain_schema

    @final
    @staticmethod
    def init_registry(bases: list[type["AutoRegistry"]] | None = None) -> None:
        """
        Load all plugins registered under ``horus.*`` entry point groups.

        This method must be called once at application boot before any Pydantic
        model that contains a registry field is instantiated. Loading a plugin
        module causes its subclasses to be defined, which triggers
        ``__init_subclass__`` and populates the relevant registry.
        """
        # If a base list is provided, only load
        # the entry point groups for those bases.
        groups_to_load: set[str]
        if bases is not None:
            groups_to_load = {
                AutoRegistry._registry_roots[b]
                for b in bases
                if b in AutoRegistry._registry_roots
            }
        # Otherwise load all entry point groups for all registry roots.
        # This is the default behavior and ensures that all plugins are loaded.
        else:
            groups_to_load = {
                group
                for group in entry_points().groups
                if group.startswith(HORUS_ENTRY_POINT_PREFIX)
            }

        for group in groups_to_load:
            horus_logger.log.debug(
                _("Initializing %(group)s registry.") % {"group": group}
            )

            for horus_plugin in entry_points(group=group):
                horus_logger.log.debug(
                    _("- %(entry_point)s")
                    % {"entry_point": horus_plugin.value}
                )

                # If a plugin fails to load, log the error and continue so
                # that a single broken plugin does not prevent the rest from
                # being registered.
                try:
                    horus_plugin.load()
                except Exception as e:
                    if horus_plugin.dist:
                        name = horus_plugin.dist.name.lower().replace("_", "-")
                        _failed_plugins.add((group, name))
                    horus_logger.log.error(
                        _("Failed to load plugin %(entry_point)s: %(error)s")
                        % {"entry_point": horus_plugin.value, "error": str(e)}
                    )
