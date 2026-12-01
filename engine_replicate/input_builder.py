"""Payload building — the input-builder half of the Engine, split out.

Mixin methods on Engine; names and behavior are unchanged from the
pre-split gold engine (`check_schema_sync` and the generators keep using
them through inheritance).
"""


from typing import Any
from .datatypes import EngineError


# Reference-list slot shapes: even when the endpoint exposes no live schema
# (e.g. minimax/h3), a single URL routed to one of these slots must stay an
# array — providers 422 on a string. Single-image slots (…_image) never match.
_URL_LIST_SLOT_SUFFIXES = ("_urls", "_images", "_videos", "_audios")


def _is_unset(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, (list, dict, tuple)) and not value


class InputBuilder:
    def _build_replicate_input(
        self, params: dict, prompt: str, item, media_type: str
    ) -> dict:
        props = self._input_props()
        replicate_input = {k: self._coerce_param_value(k, v, props) for k, v in params.items() if not _is_unset(v)}
        replicate_input.pop("prompt_prefix", None)
        replicate_input.pop("prompt_suffix", None)

        if self._takes_prompt():
            replicate_input[self._words_key()] = prompt
        ref_key = self._reference_key()
        if item.reference_urls:
            replicate_input[ref_key] = self._coerce_media_value(ref_key, item.reference_urls)
        for slot, urls in item.references.items():
            if urls or slot in self._required_slots():
                replicate_input[slot] = self._coerce_media_value(slot, urls)

        duration = item.metadata.get("duration")
        if duration is not None:
            key = str(self._profile.get("duration_param_name", "duration"))
            replicate_input[key] = self._coerce_param_value(key, duration, props)

        return replicate_input

    def _words_key(self) -> str:
        """The input the Markdown's words go in; speech models often name it otherwise."""
        return str(self._profile.get("prompt_param") or "prompt")

    def _takes_prompt(self) -> bool:
        props = self._input_props()
        return not props or self._words_key() in props

    def _may_skip_prompt(self, item) -> bool:
        """Media with no words is a whole request when the model has no prompt field or its words are optional."""
        return bool(item.reference_urls) and (
            bool(self._profile.get("prompt_optional")) or not self._takes_prompt()
        )

    def _reference_key(self) -> str:
        for key in ("image_url_param", "reference_param"):
            value = self._profile.get(key)
            if value:
                return str(value)
        return "image_input"

    def _required_slots(self) -> set[str]:
        return set(self._profile.get("required_slots") or [])

    def _input_props(self) -> dict:
        if self._input_props_cache is not None:
            return self._input_props_cache
        props: dict = {}
        try:
            import replicate

            client = replicate.Client(api_token=self._resolve_api_key())
            model = client.models.get(str(self._profile.get("endpoint", "")).split(":")[0])
            schema = getattr(model.latest_version, "openapi_schema", None) or {}
            raw = (
                schema.get("components", {})
                .get("schemas", {})
                .get("Input", {})
                .get("properties", {})
            ) or {}
            props = {
                key: self._resolve_schema_refs(value, schema)
                for key, value in raw.items()
                if isinstance(value, dict)
            }
        except Exception:
            props = {}
        if not isinstance(props, dict):
            props = {}
        self._input_props_cache = props
        return props

    def _resolve_schema_refs(self, node, root: dict):
        if not isinstance(node, dict):
            return node
        resolved: dict = {}
        if "$ref" in node and isinstance(node["$ref"], str):
            target: Any = root
            for part in node["$ref"].lstrip("#/").split("/"):
                target = target.get(part) if isinstance(target, dict) else None
                if target is None:
                    break
            if isinstance(target, dict):
                resolved.update(self._resolve_schema_refs(target, root))
        resolved.update({k: v for k, v in node.items() if k not in ("$ref", "allOf")})
        for fragment in node.get("allOf", []):
            merged = self._resolve_schema_refs(fragment, root)
            if isinstance(merged, dict):
                for k, v in merged.items():
                    resolved.setdefault(k, v)
        return resolved

    def _coerce_param_value(self, key: str, value, props: dict):
        param = props.get(key, {})
        param_type = param.get("type") if isinstance(param, dict) else None
        if not isinstance(value, str):
            return value
        if param_type == "integer":
            try:
                return int(value)
            except ValueError:
                return value
        if param_type == "number":
            try:
                return float(value)
            except ValueError:
                return value
        if param_type == "boolean":
            lowered = value.strip().lower()
            if lowered in {"true", "yes", "1", "on"}:
                return True
            if lowered in {"false", "no", "0", "off"}:
                return False
        return value

    def _coerce_media_value(self, key: str, urls: list[str]) -> str | list[str]:
        """Shape URLs for a media parameter against the model's schema.

        String-typed params (start_image, end_image, image, ...) receive a
        single URL; array-typed params (reference_images, ...) receive the
        full list. When the schema is unknown, a profile-declared
        reference-list slot (``reference_image_urls``, ``reference_images``,
        ...) still receives the full list — a single URL sent as a string is a
        provider 422 (minimax/h3). Other params keep the historical fallback:
        a single URL degrades to a string, multiple URLs stay a list.

        Raises:
            EngineError: multiple URLs routed to a string-typed param — the
                provider can only accept one, so the extra media must never
                be silently dropped.
        """
        if not urls:
            return []
        param = self._input_props().get(key, {})
        param_type = param.get("type") if isinstance(param, dict) else None
        if param_type == "array":
            return urls
        if param_type == "string":
            if len(urls) > 1:
                raise EngineError(
                    f"Param '{key}' accepts a single media URL but {len(urls)} "
                    f"were provided — fix the markdown: {urls}"
                )
            return urls[0]
        declared_slots = self._profile.get("slots") or []
        if param_type is None and key in declared_slots and key.endswith(
            _URL_LIST_SLOT_SUFFIXES
        ):
            return urls
        return urls[0] if len(urls) == 1 else urls
