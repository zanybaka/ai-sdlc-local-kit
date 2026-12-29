"""ZCode's per-run mutable home; the vendor CLI owns login and encryption."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

ZCODE_HOME_NAME = "zcode-home"
ZCODE_SEED_FILES = ("provider_config.json", "credentials.json", "credential-secret", "credential-source")


def zcode_seed_home(env: dict[str, str], backend: dict[str, Any]) -> Path:
    return Path(str(backend.get("zcode_seed_home") or env.get("ZCODE_AI_TASK_SEED_HOME")
                    or Path.home() / ".zcode" / "ai-task-seed")).expanduser()


def _backend_env(backend: dict[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    extra = backend.get("env", {})
    if isinstance(extra, dict):
        env.update({str(key): str(value) for key, value in extra.items()})
    return env


# ---------------------------------------------------------------------------
# native capability mirror.
#
# Everything below re-implements — read-only, on the seed and the installed
# bundle — the exact decode → resolve → select pipeline of the installed
# standalone CLI 0.17.3 (ZCode app v3.19.0, glm/zcode.cjs, bundle SHA-256
# 6b84e928d9258fe020c6ab8c75fa2c123b0cd658fe43c0ce141a13df677fb0ea), so the runner
# admits exactly the selections the native registry marks selectable and
# refuses everything the vendor would silently fall back on. Function-level
# provenance, by bundle symbol:
#
#   decodeProviderConfigFile / decodeZCodeBuiltinRelease : strict versioned
#     JSON decode (k4e/F_e, Zxs/A4s, UCr/zCr, Hst/Gst, Wc).
#   ConfigOverlay / ProviderConfigMap / ProviderConfigResolver.resolve :
#     overlay semantics (overlayValue keeps base only when the key is absent;
#     null clears) and the provider merge order — account overlay onto builtin
#     rules, template beneath rule config, personal rules overlaid last.
#   zHn / qHn / Qst : the standalone account catalog (zhipu-account providers
#     restricted to access mode "individual-coding-plan" with an accountType
#     and a non-empty builtin model list) and credential-derived entitlement
#     (identity credential plus the auth-source-selected token); an unreadable
#     credential store fails closed the same way.
#   ModelConfigRules.resolve : model config = ordered overlays of model /
#     model-api / provider-site / template-model / exact provider-model rules,
#     a manual-provider-model rule collapsing the accumulated config to the
#     manual-editable subset first (O4s/ACr semantics), full-match
#     case-insensitive regexes, and provider-site rules keyed on the
#     normalized base URL.
#   createRegistryProviderConfig / createRegistryModelConfig (qxs/r1r over
#     NCr/Oq) : completeness validation — only fully configured providers and
#     models are executable; only executable models enter the registry.
#   resolveInitialModelSelection / isSelectable / validateModelSelectionOptions
#     (sat/Hxs/L_e) : the configured default is used only when it is itself
#     selectable — registry provider, not hidden, executable model, and a
#     declared reasoning level — otherwise the vendor falls back to the first
#     registry model, which is exactly the silent substitution this runner
#     refuses instead of dispatching.
#
# The map expressions inside optionSpecs are the vendor's own option-map DSL
# (a restricted CEL: TLe/_Cr/dcn/fcn/fCr). The mirror compiles that documented
# grammar — tokenizer, precedence parser and the "returns a JSON object" rule —
# without evaluating arbitrary seed code.
# ---------------------------------------------------------------------------

MAX_SCHEMA_VERSION = 1

_API_TYPES = {"anthropic-messages", "openai-chat-completions", "openai-responses"}
_PROVIDER_GROUPS = {"standard-personal", "zai-family", "bigmodel-family"}
_ACCOUNT_MODES = {"start-plan", "individual-coding-plan", "team-coding-plan",
                  "off-peak", "highspeed"}
_API_KEY_ACCESS_TYPES = {"api-key", "zhipu-coding-plan-api-key"}
_LOGO_KEYS = {"type", "key"}
_PROVIDER_CONFIG_KEYS = {"group", "logo", "access", "api", "builtinModelIds",
                         "personalModelIds", "modelOrder", "visibility"}
_PROVIDER_RULE_KEYS = {"providerId", "templateId", "providerName", "enabled", "config"}
_MODEL_CONFIG_KEYS = {"enabled", "properties", "optionSpecs"}
_PROPERTIES_KEYS = {"requiresMfjsToolSchema", "contextWindow", "inputFormat",
                    "outputFormat", "supportsToolCall", "supportsJsonSchemaOutput",
                    "supportsNativeWebSearch", "supportsMidConversationSystem"}
_INPUT_FORMAT_KEYS = {"supportsText", "supportsImage", "supportsVideo",
                      "supportsAudio", "supportsPdf"}
_OUTPUT_FORMAT_KEYS = {"supportsText"}
_OPTION_SPEC_KEYS = {"reasoningLevel", "maxOutputTokens"}
_MANUAL_PROPERTIES_KEYS = {"contextWindow", "supportsJsonSchemaOutput",
                           "supportsNativeWebSearch", "supportsMidConversationSystem",
                           "inputFormat"}
_MANUAL_INPUT_FORMAT_KEYS = {"supportsImage", "supportsVideo", "supportsPdf"}
_MISSING = object()


class _ConfigError(ValueError):
    """The file is outside the vendor schema; the installed CLI refuses it."""


def _strict_keys(value: Any, allowed: set[str], path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _ConfigError(f"{path} is not an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _ConfigError(f"{path} carries unsupported keys {unknown}")
    return value


def _need(condition: bool, path: str, detail: str) -> None:
    if not condition:
        raise _ConfigError(f"{path} {detail}")


def _is_str_min1(value: Any) -> bool:
    # Raw z.string().min(1): the native check is string length, not a trim.
    # Python's str.strip() would also remove code points the vendor keeps —
    # U+001C..U+001F and U+0085 — over-refusing raw ids, names, template ids,
    # model ids, regex and API-key fields the installed CLI admits. Fields
    # whose contract is z.string().trim().min(1) use _native_trim first.
    return isinstance(value, str) and len(value) > 0


# ECMAScript String.prototype.trim removes exactly the WhiteSpace and
# LineTerminator code points — including U+FEFF — while Python's str.strip()
# removes a different set: it keeps U+FEFF but removes U+001C..U+001F and
# U+0085, which the native decoder keeps. The vendor schema's
# z.string().trim() (Wc selection ids) and Acn's per-id t.trim() (model
# membership lists) are the native set, so a padded id native keeps must
# stay padded here too — trimming it would silently substitute another
# provider/model/member where native refuses or falls back.
_NATIVE_TRIM_CHARS = (
    "\t\n\v\f\r \xa0\ufeff"
    "\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _native_trim(value: str) -> str:
    """The exact ECMAScript String.trim set — no Python-only extras."""
    return value.strip(_NATIVE_TRIM_CHARS)


def _is_native_trimmed_min1(value: Any) -> bool:
    return isinstance(value, str) and len(_native_trim(value)) > 0


def _is_native_trimmed_str_array(value: Any) -> bool:
    return isinstance(value, list) and all(
        _is_native_trimmed_min1(item) for item in value
    )


_JSON_MAX_SAFE_INTEGER = 2 ** 53 - 1


def _decode_json(text: str) -> Any:
    """JSON.parse semantics for the vendor decode paths.

    A bare NaN/Infinity literal is not JSON and a magnitude that overflows to
    a non-finite double is not a number the vendor schema can carry; both
    refuse at parse instead of leaking raw inf/nan into the schema checks.
    """
    def _finite(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value):
            raise _ConfigError(f"non-finite number literal {raw!r}")
        return value

    def _reject(raw: str) -> None:
        raise _ConfigError(f"unsupported literal {raw!r}")

    return json.loads(text, parse_float=_finite, parse_constant=_reject)


def _is_positive_int(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0 < value <= _JSON_MAX_SAFE_INTEGER
    # JSON has one number type: an integral double inside the safe range is an
    # integer to the vendor schema (1.0); a non-integral or unsafe one is not.
    if isinstance(value, float):
        return value.is_integer() and 0 < value <= _JSON_MAX_SAFE_INTEGER
    return False


def _is_nonnegative_int(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0 <= value <= _JSON_MAX_SAFE_INTEGER
    if isinstance(value, float):
        return value.is_integer() and 0 <= value <= _JSON_MAX_SAFE_INTEGER
    return False


def _is_str_array(value: Any) -> bool:
    return isinstance(value, list) and all(_is_str_min1(item) for item in value)


def _is_record_of_str(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def _rule_pattern(value: Any, path: str, field: str, pending: list) -> None:
    """Vst shape gate: a non-empty string whose COMPILE validity is a native
    JavaScript RegExp question, not a Python one.

    The pattern is collected for the same batched new RegExp() pass the
    capability load already runs — Python's re grammar differs both ways
    (it admits (?P<x>…) which native rejects, rejects (?<x>…) which native
    accepts), so compiling it here would admit a registry the vendor
    refuses or refuse one it accepts.
    """
    _need(isinstance(value, str) and len(value) > 0, path,
          f"needs a valid {field}")
    pending.append((path, field, value))


# --- the vendor option-map DSL (TLe / _Cr / dcn / fcn) --------------------
#
# The restricted CEL the bundle compiles each option-map expression with.
# Tokenizer (_Cr): identifiers, quoted strings, JSON numbers, the two- and
# one-character operators and the punctuation below. Parser (dcn):
# conditional over || over && over equality over relational over additive
# over multiplicative over unary over primary; primary is a number, string,
# the declared input variable, a boolean or null literal, a parenthesized
# expression, or an array/object literal (string keys, no duplicates).
# Member access and function calls are rejected, and the result must be a
# JSON object (fcn): an object literal, or a conditional whose branches
# recursively satisfy the same rule. No eval anywhere — this is a pure
# grammar check of the documented surface.

# The native CEL lexer skips the ECMAScript whitespace set — the same set
# String.trim removes: U+FEFF is skipped, while U+001C..U+001F and U+0085
# (Python-only whitespace) terminate tokenization as unsupported characters,
# inside and around option maps alike. Quoted literal contents are untouched.
_CEL_WHITESPACE = frozenset(_NATIVE_TRIM_CHARS)
_CEL_TWO_CHAR_OPS = frozenset(("&&", "||", "==", "!=", "<=", ">="))
_CEL_ONE_CHAR_OPS = frozenset("+-*/%!<>")
_CEL_PUNCT = frozenset("{}[](),:?.")
_CEL_ESCAPES = {
    "'": "'", '"': '"', "\\": "\\",
    "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
}


class _CelError(ValueError):
    """The option-map expression is outside the vendor's restricted grammar."""


def _cel_tokenize(source: str) -> list[tuple[str, Any]]:
    """_Cr: tokenize the restricted CEL source into (kind, value) pairs."""
    tokens: list[tuple[str, Any]] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char in _CEL_WHITESPACE:
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            body: list[str] = []
            closed = False
            while index < length:
                char = source[index]
                if char == quote:
                    closed = True
                    index += 1
                    break
                if char in ("\n", "\r"):
                    raise _CelError("unterminated string literal")
                if char != "\\":
                    body.append(char)
                    index += 1
                    continue
                index += 1
                if index >= length:
                    raise _CelError("unterminated string escape")
                esc = source[index]
                if esc in _CEL_ESCAPES:
                    body.append(_CEL_ESCAPES[esc])
                    index += 1
                    continue
                if esc == "u":
                    digits = source[index + 1:index + 5]
                    if len(digits) != 4 or not all(
                        c in "0123456789abcdefABCDEF" for c in digits
                    ):
                        raise _CelError("invalid unicode escape")
                    body.append(chr(int(digits, 16)))
                    index += 5
                    continue
                raise _CelError(f"unsupported string escape \\{esc}")
            if not closed:
                raise _CelError("unterminated string literal")
            tokens.append(("string", "".join(body)))
            continue
        if char in "0123456789":
            # The native lexer reads ASCII digits only; Python's \d would
            # accept decimal digits of other scripts (e.g. ١) that the
            # vendor tokenizer rejects outright.
            match = re.match(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", source[index:])
            if not match:
                raise _CelError("invalid number literal")
            text = match[0]
            number = float(text)
            if not math.isfinite(number) or (
                number == int(number) and abs(number) > 2**53 - 1
            ):
                raise _CelError("number literal is not JSON-safe")
            tokens.append(("number", number))
            index += len(text)
            continue
        if char.isascii() and (char.isalpha() or char == "_"):
            end = index + 1
            while end < length and source[end].isascii() and (
                source[end].isalnum() or source[end] == "_"
            ):
                end += 1
            tokens.append(("identifier", source[index:end]))
            index = end
            continue
        two = source[index:index + 2]
        if two in _CEL_TWO_CHAR_OPS:
            tokens.append(("operator", two))
            index += 2
            continue
        if char in _CEL_ONE_CHAR_OPS:
            tokens.append(("operator", char))
            index += 1
            continue
        if char in _CEL_PUNCT:
            tokens.append(("punctuation", char))
            index += 1
            continue
        raise _CelError(f"unsupported token {char!r}")
    tokens.append(("eof", ""))
    return tokens


class _CelParser:
    """dcn: the precedence parser over the restricted CEL token stream."""

    def __init__(self, tokens: list[tuple[str, Any]], variable: str) -> None:
        self.tokens = tokens
        self.variable = variable
        self.index = 0

    def current(self) -> tuple[str, Any]:
        return self.tokens[min(self.index, len(self.tokens) - 1)]

    def advance(self) -> tuple[str, Any]:
        token = self.current()
        if token[0] != "eof":
            self.index += 1
        return token

    def consume(self, value: str) -> bool:
        if self.current()[1] != value:
            return False
        self.index += 1
        return True

    def expect(self, value: str) -> None:
        token = self.current()
        if token[1] != value:
            raise _CelError(f"expected {value!r}")
        self.index += 1

    def parse(self) -> tuple[str, Any]:
        node = self.parse_conditional()
        token = self.current()
        if token[0] != "eof":
            if token[1] == ".":
                raise _CelError("member access is not supported")
            if token[1] == "(":
                raise _CelError("function calls are not supported")
            raise _CelError(f"unexpected token {token[1]!r}")
        return node

    def parse_conditional(self) -> tuple[str, Any]:
        node = self.parse_or()
        if not self.consume("?"):
            return node
        when_true = self.parse_conditional()
        self.expect(":")
        when_false = self.parse_conditional()
        return ("conditional", node, when_true, when_false)

    def _binary(self, inner, operators: frozenset) -> tuple[str, Any]:
        node = inner()
        while self.current()[0] == "operator" and self.current()[1] in operators:
            operator = self.advance()[1]
            node = ("binary", operator, node, inner())
        return node

    def parse_or(self) -> tuple[str, Any]:
        return self._binary(self.parse_and, _CEL_TWO_CHAR_OPS & {"||"})

    def parse_and(self) -> tuple[str, Any]:
        return self._binary(self.parse_equality, _CEL_TWO_CHAR_OPS & {"&&"})

    def parse_equality(self) -> tuple[str, Any]:
        return self._binary(self.parse_relational, {"==", "!="})

    def parse_relational(self) -> tuple[str, Any]:
        return self._binary(self.parse_additive, {"<", "<=", ">", ">="})

    def parse_additive(self) -> tuple[str, Any]:
        return self._binary(self.parse_multiplicative, {"+", "-"})

    def parse_multiplicative(self) -> tuple[str, Any]:
        return self._binary(self.parse_unary, {"*", "/", "%"})

    def parse_unary(self) -> tuple[str, Any]:
        token = self.current()
        if token[0] == "operator" and token[1] in ("!", "-", "+"):
            self.index += 1
            return ("unary", token[1], self.parse_unary())
        return self.parse_primary()

    def parse_primary(self) -> tuple[str, Any]:
        token = self.advance()
        if token[0] in ("number", "string"):
            return ("literal", token[1])
        if token[0] == "identifier":
            if self.current()[1] == "(":
                raise _CelError("function calls are not supported")
            if token[1] == self.variable:
                return ("input",)
            if token[1] in ("true", "false"):
                return ("literal", token[1] == "true")
            if token[1] == "null":
                return ("literal", None)
            raise _CelError(f"unknown identifier {token[1]!r}")
        if token[1] == "(":
            node = self.parse_conditional()
            self.expect(")")
            return node
        if token[1] == "[":
            elements = []
            if not self.consume("]"):
                elements.append(self.parse_conditional())
                while self.consume(","):
                    elements.append(self.parse_conditional())
                self.expect("]")
            return ("array", elements)
        if token[1] == "{":
            entries = []
            keys: set[Any] = set()
            if not self.consume("}"):
                while True:
                    key_token = self.advance()
                    if key_token[0] != "string":
                        raise _CelError("object keys must be string literals")
                    if key_token[1] in keys:
                        raise _CelError(f"duplicate object key {key_token[1]!r}")
                    keys.add(key_token[1])
                    self.expect(":")
                    entries.append((key_token[1], self.parse_conditional()))
                    if not self.consume(","):
                        break
                self.expect("}")
            return ("object", entries)
        raise _CelError(f"unexpected token {token[1]!r}")


def _cel_returns_object(node: tuple[str, Any]) -> bool:
    """fcn: the expression must produce a JSON object, through conditionals."""
    if node[0] == "object":
        return True
    if node[0] == "conditional":
        return _cel_returns_object(node[2]) and _cel_returns_object(node[3])
    return False


def _is_option_map(value: Any, variable: str) -> bool:
    """CCr + TLe: a compilable restricted-CEL expression returning an object."""
    if not _is_str_min1(value):
        return False
    try:
        # The tokenizer skips the native whitespace set itself; only the
        # padding trim must agree — Python's strip would admit U+0085/U+001C
        # padding the native lexer rejects and drop the U+FEFF it accepts.
        node = _CelParser(_cel_tokenize(_native_trim(value)), variable).parse()
    except _CelError:
        return False
    return _cel_returns_object(node)


def _sparse_object(value: Any, allowed: set[str], path: str) -> dict[str, Any]:
    return _strict_keys(value, allowed, path)


# --- selection shape (Wc) -------------------------------------------------

def _check_selection_shape(selection: Any, path: str = "defaultModelSelection") -> dict[str, Any]:
    selection = _strict_keys(selection, {"providerId", "modelId", "options"}, path)
    _need(_is_native_trimmed_min1(selection.get("providerId")), path,
          "needs a non-empty providerId")
    _need(_is_native_trimmed_min1(selection.get("modelId")), path,
          "needs a non-empty modelId")
    # Wc decodes every field through z.string().trim().min(1): the canonical
    # value is the ECMAScript-trimmed one — capability lookup and the full
    # binding both consume it. Enum/regex fields whose contract does not
    # trim stay raw.
    selection["providerId"] = _native_trim(selection["providerId"])
    selection["modelId"] = _native_trim(selection["modelId"])
    options = selection.get("options")
    if options is not None:
        options = _strict_keys(options, {"reasoningLevel"}, f"{path}.options")
        if "reasoningLevel" in options:
            _need(_is_native_trimmed_min1(options["reasoningLevel"]),
                  f"{path}.options.reasoningLevel", "needs a non-empty string")
            options["reasoningLevel"] = _native_trim(options["reasoningLevel"])
    return selection


# --- sparse config shapes (Dq / Mq / Sxs / DCr / MCr, lj() field semantics) -

def _check_sparse_reasoning_level(value: Any, path: str) -> None:
    if value is None:
        return
    value = _sparse_object(value, {"values", "map"}, path)
    if "values" in value and value["values"] is not None:
        values = value["values"]
        _need(isinstance(values, list) and len(values) > 0
              and all(_is_str_min1(item) for item in values)
              and len(set(values)) == len(values),
              f"{path}.values", "needs unique non-empty strings")
    if "map" in value and value["map"] is not None:
        _need(_is_option_map(value["map"], "reasoningLevel"), f"{path}.map",
              "needs a compilable option map (restricted CEL returning a JSON object)")


def _check_sparse_limit_spec(value: Any, path: str) -> None:
    if value is None:
        return
    value = _sparse_object(value, {"max", "map"}, path)
    if "max" in value and value["max"] is not None:
        _need(_is_positive_int(value["max"]), f"{path}.max", "needs a positive integer")
    if "map" in value and value["map"] is not None:
        _need(_is_option_map(value["map"], "maxOutputTokens"), f"{path}.map",
              "needs a compilable option map (restricted CEL returning a JSON object)")


def _check_format_flags(value: Any, allowed: set[str], path: str) -> None:
    if value is None:
        return
    value = _sparse_object(value, allowed, path)
    for key, item in value.items():
        if item is not None:
            _need(isinstance(item, bool), f"{path}.{key}", "needs a boolean")


def _check_sparse_model_config(config: Any, path: str) -> None:
    """Dq: the sparse model overlay shape every model rule carries."""
    _need(isinstance(config, dict), path, "needs an object")
    config = _strict_keys(config, _MODEL_CONFIG_KEYS, path)
    if "enabled" in config and config["enabled"] is not None:
        _need(isinstance(config["enabled"], bool), f"{path}.enabled", "needs a boolean")
    properties = config.get("properties")
    if properties is not None:
        properties = _sparse_object(properties, _PROPERTIES_KEYS, f"{path}.properties")
        for key in _PROPERTIES_KEYS - {"inputFormat", "outputFormat"}:
            if key in properties and properties[key] is not None:
                if key == "contextWindow":
                    _need(_is_positive_int(properties[key]),
                          f"{path}.properties.contextWindow", "needs a positive integer")
                else:
                    _need(isinstance(properties[key], bool),
                          f"{path}.properties.{key}", "needs a boolean")
        _check_format_flags(properties.get("inputFormat"), _INPUT_FORMAT_KEYS,
                            f"{path}.properties.inputFormat")
        _check_format_flags(properties.get("outputFormat"), _OUTPUT_FORMAT_KEYS,
                            f"{path}.properties.outputFormat")
    option_specs = config.get("optionSpecs")
    if option_specs is not None:
        option_specs = _sparse_object(option_specs, _OPTION_SPEC_KEYS, f"{path}.optionSpecs")
        _check_sparse_reasoning_level(option_specs.get("reasoningLevel"),
                                      f"{path}.optionSpecs.reasoningLevel")
        _check_sparse_limit_spec(option_specs.get("maxOutputTokens"),
                                 f"{path}.optionSpecs.maxOutputTokens")


def _check_manual_model_config(config: Any, path: str) -> dict[str, Any]:
    """xcn/M8 plus the O4s legacy normalize: manual rules are fully specified.

    The manual-editable subset requires every field it declares (contextWindow,
    the editable flags and format bits, complete reasoning and token specs). A
    config that fails that shape may still be a legacy complete model config
    (R4s) or a manual config carrying requiresMfjsToolSchema (P4s); either is
    projected down to the editable subset. Anything else is undecodable.
    """
    _need(isinstance(config, dict), path, "needs an object")
    unknown = set(config) - _MODEL_CONFIG_KEYS
    _need(not unknown, path, f"carries unsupported keys {sorted(unknown)}")
    if "enabled" in config and not (config["enabled"] is None or isinstance(config["enabled"], bool)):
        raise _ConfigError(f"{path}.enabled needs a boolean")

    props = config.get("properties")
    specs = config.get("optionSpecs")
    level = specs.get("reasoningLevel") if isinstance(specs, dict) else None
    limit = specs.get("maxOutputTokens") if isinstance(specs, dict) else None
    manual_spec_ok = (
        isinstance(specs, dict) and set(specs) <= _OPTION_SPEC_KEYS
        and isinstance(level, dict) and set(level) <= {"values", "map"}
        and _is_str_array(level.get("values"))
        and len(set(level["values"])) == len(level["values"])
        and _is_option_map(level.get("map"), "reasoningLevel")
        and isinstance(limit, dict) and set(limit) <= {"max"}
        and _is_positive_int(limit.get("max"))
    )
    manual_prop_ok = (
        isinstance(props, dict)
        and set(props) <= _MANUAL_PROPERTIES_KEYS | {"requiresMfjsToolSchema"}
        and _is_positive_int(props.get("contextWindow"))
        and all(isinstance(props.get(key), bool) for key in
                ("supportsJsonSchemaOutput", "supportsNativeWebSearch",
                 "supportsMidConversationSystem"))
        and isinstance(props.get("inputFormat"), dict)
        and set(props["inputFormat"]) <= _MANUAL_INPUT_FORMAT_KEYS
        and all(isinstance(props["inputFormat"].get(key), bool)
                for key in _MANUAL_INPUT_FORMAT_KEYS)
        and ("requiresMfjsToolSchema" not in props
             or isinstance(props["requiresMfjsToolSchema"], bool))
    )
    input_format = props.get("inputFormat") if isinstance(props, dict) else None
    output_format = props.get("outputFormat") if isinstance(props, dict) else None
    complete_prop_ok = (
        isinstance(props, dict) and set(props) <= _PROPERTIES_KEYS
        and isinstance(props.get("requiresMfjsToolSchema"), bool)
        and _is_positive_int(props.get("contextWindow"))
        and isinstance(input_format, dict) and set(input_format) <= _INPUT_FORMAT_KEYS
        and all(isinstance(input_format.get(key), bool) for key in _INPUT_FORMAT_KEYS)
        and isinstance(output_format, dict) and set(output_format) <= _OUTPUT_FORMAT_KEYS
        and all(isinstance(output_format.get(key), bool) for key in _OUTPUT_FORMAT_KEYS)
        and all(isinstance(props.get(key), bool) for key in
                ("supportsToolCall", "supportsJsonSchemaOutput",
                 "supportsNativeWebSearch", "supportsMidConversationSystem"))
    )
    complete_spec_ok = (
        isinstance(specs, dict) and set(specs) <= _OPTION_SPEC_KEYS
        and isinstance(level, dict) and set(level) <= {"values", "map"}
        and _is_str_array(level.get("values"))
        and len(set(level["values"])) == len(level["values"])
        and _is_option_map(level.get("map"), "reasoningLevel")
        and isinstance(limit, dict) and set(limit) <= {"max", "map"}
        and _is_positive_int(limit.get("max"))
        and _is_option_map(limit.get("map"), "maxOutputTokens")
    )
    if not ((manual_prop_ok and manual_spec_ok)
            or (complete_prop_ok and complete_spec_ok)):
        raise _ConfigError(
            f"{path} is neither a manual-editable model config nor a complete legacy one"
        )
    picked: dict[str, Any] = {}
    if "enabled" in config:
        picked["enabled"] = config["enabled"]
    picked["properties"] = {
        key: props[key] for key in _MANUAL_PROPERTIES_KEYS - {"inputFormat"}
        if key in props
    }
    picked["properties"]["inputFormat"] = {
        key: input_format[key] for key in _MANUAL_INPUT_FORMAT_KEYS if key in input_format
    }
    picked["optionSpecs"] = {
        "reasoningLevel": {
            key: level[key] for key in ("values", "map") if key in level
        },
        "maxOutputTokens": {"max": limit["max"]},
    }
    return picked


def _check_access_config(access: Any, path: str, *, personal: bool) -> None:
    """Sxs personal access or the builtin/template api-key access shapes."""
    if access is None:
        return
    access = _strict_keys(
        access,
        {"type", "apiKey", "apiKeyManagementUrl", "accountType", "mode", "entitled"},
        path,
    )
    access_type = access.get("type")
    if isinstance(access_type, str) and access_type in _API_KEY_ACCESS_TYPES:
        _need(set(access) <= {"type", "apiKey", "apiKeyManagementUrl"},
              path, "api-key access accepts type/apiKey/apiKeyManagementUrl only")
        if "apiKey" in access and access["apiKey"] is not None:
            _need(isinstance(access["apiKey"], str), f"{path}.apiKey", "needs a string")
        if "apiKeyManagementUrl" in access and access["apiKeyManagementUrl"] is not None:
            _need(isinstance(access["apiKeyManagementUrl"], str),
                  f"{path}.apiKeyManagementUrl", "needs a string")
        return
    if access_type == "zhipu-account":
        _need(not personal, path,
              "a zhipu-account access block is only valid in the built-in registry")
        _need(set(access) <= {"type", "accountType", "mode", "entitled"},
              path, "account access accepts type/accountType/mode/entitled only")
        if "accountType" in access and access["accountType"] is not None:
            _need(isinstance(access["accountType"], str)
                  and access["accountType"] in {"zai", "bigmodel"},
                  f"{path}.accountType", "needs zai or bigmodel")
        if "mode" in access and access["mode"] is not None:
            _need(isinstance(access["mode"], str) and access["mode"] in _ACCOUNT_MODES,
                  f"{path}.mode", "needs a known account mode")
        if "entitled" in access and access["entitled"] is not None:
            _need(isinstance(access["entitled"], bool), f"{path}.entitled", "needs a boolean")
        return
    raise _ConfigError(f"{path}.type {access_type!r} is not a known access type")


def _check_api_config(api: Any, path: str) -> None:
    """DCr builtin api or MCr personal api — baseUrl is a string at decode.

    Both schemas accept a bare string here; new URL() validity is enforced
    later — decode-gated for the builtin registry (DCr .url()) through
    _url_check_requests, completeness-gated for the merged config (qst)
    through _provider_config_issues.
    """
    if api is None:
        return
    api = _strict_keys(api, {"type", "baseUrl", "headers"}, path)
    if "type" in api and api["type"] is not None:
        _need(isinstance(api["type"], str) and api["type"] in _API_TYPES,
              f"{path}.type", "needs a known API type")
    if "baseUrl" in api and api["baseUrl"] is not None:
        _need(isinstance(api["baseUrl"], str), f"{path}.baseUrl", "needs a string")
    if "headers" in api and api["headers"] is not None:
        _need(_is_record_of_str(api["headers"]), f"{path}.headers",
              "needs a string map")


def _check_provider_config(config: Any, path: str, *, personal: bool) -> None:
    """Mq minus what each rule kind forbids (Ixs / BCr / jCr tailored)."""
    _need(isinstance(config, dict), path, "needs an object")
    forbidden = {"builtinModelIds"} if personal else {"personalModelIds", "modelOrder"}
    present_forbidden = forbidden & set(config)
    _need(not present_forbidden, path,
          f"carries keys this rule kind cannot declare {sorted(present_forbidden)}")
    config = _strict_keys(config, _PROVIDER_CONFIG_KEYS, path)
    if not personal:
        _need("group" in config, f"{path}.group",
              "is required on a built-in provider rule")
    if "group" in config:
        group = config["group"]
        if group is None:
            # withoutGroup: a personal null keeps the builtin family owner on
            # overlay; a standalone personal provider stays incomplete exactly
            # like a missing group. Null is a supported absence, not a group.
            _need(personal, f"{path}.group", "needs a known group")
        else:
            _need(isinstance(group, str), f"{path}.group", "needs a string")
            _need(group in _PROVIDER_GROUPS, f"{path}.group", "needs a known group")
            if personal:
                _need(group == "standard-personal", f"{path}.group",
                      "personal providers belong to standard-personal")
            else:
                _need(group in {"zai-family", "bigmodel-family"},
                      f"{path}.group", "built-in providers declare a vendor family")
    logo = config.get("logo")
    if logo is not None:
        logo = _strict_keys(logo, _LOGO_KEYS, f"{path}.logo")
        _need(logo.get("type") == "builtin" and _is_str_min1(logo.get("key")),
              f"{path}.logo", "needs a builtin logo key")
    _check_access_config(config.get("access"), f"{path}.access", personal=personal)
    _check_api_config(config.get("api"), f"{path}.api")
    for key in ("builtinModelIds", "personalModelIds", "modelOrder"):
        if key in config and config[key] is not None:
            _need(_is_native_trimmed_str_array(config[key]), f"{path}.{key}",
                  "needs non-empty strings")
            # Acn: each id is trimmed with the native String.trim set at
            # construction — membership and ordering resolve on that value.
            config[key] = [_native_trim(item) for item in config[key]]
    if "visibility" in config and config["visibility"] is not None:
        _need(isinstance(config["visibility"], str)
              and config["visibility"] in {"visible", "hidden"},
              f"{path}.visibility", "needs visible or hidden")


def _decode_provider_rule(rule: Any, path: str, *, personal: bool) -> dict[str, Any]:
    rule = _strict_keys(rule, _PROVIDER_RULE_KEYS, path)
    _need(_is_str_min1(rule.get("providerId")), path, "needs a non-empty providerId")
    if "templateId" in rule and rule["templateId"] is not None:
        _need(_is_str_min1(rule["templateId"]), f"{path}.templateId", "needs a string")
    if "providerName" in rule and rule["providerName"] is not None:
        _need(_is_str_min1(rule["providerName"]), f"{path}.providerName", "needs a string")
    if "enabled" in rule:
        _need(isinstance(rule["enabled"], bool), f"{path}.enabled", "needs a boolean")
    _need("config" in rule, path, "needs a config object")
    _check_provider_config(rule["config"], f"{path}.config", personal=personal)
    if personal and str(rule["providerId"]).startswith("account:"):
        _need("access" not in rule["config"], f"{path}.config.access",
              "is reserved to the built-in registry for account providers")
    return rule


def _decode_exact_model_rule(rule: Any, path: str, *, manual: bool) -> dict[str, Any]:
    keys = {"providerId", "modelId", "config"}
    rule = _strict_keys(rule, keys, path)
    _need(_is_str_min1(rule.get("providerId")), path, "needs a non-empty providerId")
    _need(_is_str_min1(rule.get("modelId")), path, "needs a non-empty modelId")
    _need(isinstance(rule.get("config"), dict), path, "needs a config object")
    if manual:
        rule = {**rule, "config": _check_manual_model_config(rule["config"], f"{path}.config")}
    else:
        _check_sparse_model_config(rule["config"], f"{path}.config")
    return rule


def _decode_template_model_rule(rule: Any, path: str) -> dict[str, Any]:
    rule = _strict_keys(rule, {"templateId", "modelId", "config"}, path)
    _need(_is_str_min1(rule.get("templateId")), path, "needs a non-empty templateId")
    _need(_is_str_min1(rule.get("modelId")), path, "needs a non-empty modelId")
    _need(isinstance(rule.get("config"), dict), path, "needs a config object")
    _check_sparse_model_config(rule["config"], f"{path}.config")
    return rule


def _decode_match_model_rule(
    rule: Any, path: str, *, api: bool, site: bool, pending: list
) -> dict[str, Any]:
    allowed = {"modelMatch", "config"} | ({"apiTypeMatch"} if api else set()) | (
        {"baseUrlMatch", "apiTypeMatch"} if site else set()
    )
    rule = _strict_keys(rule, allowed, path)
    _rule_pattern(rule.get("modelMatch"), path, "modelMatch", pending)
    if api:
        _rule_pattern(rule.get("apiTypeMatch"), path, "apiTypeMatch", pending)
    if site:
        _rule_pattern(rule.get("baseUrlMatch"), path, "baseUrlMatch", pending)
        if "apiTypeMatch" in rule and rule["apiTypeMatch"] is not None:
            _rule_pattern(rule["apiTypeMatch"], path, "apiTypeMatch", pending)
    _need(isinstance(rule.get("config"), dict), path, "needs a config object")
    _check_sparse_model_config(rule["config"], f"{path}.config")
    return rule


def _decode_personal_config(data: Any) -> dict[str, Any]:
    """k4e/A4s: the seed provider configuration, strict schemaVersion 1."""
    top = _strict_keys(data, {"schemaVersion", "config"}, "provider_config")
    version = top.get("schemaVersion")
    _need(_is_nonnegative_int(version), "provider_config.schemaVersion",
          "needs a non-negative integer")
    _need(version == MAX_SCHEMA_VERSION, "provider_config.schemaVersion",
          f"{version!r} is outside what the installed CLI supports "
          f"(schemaVersion {MAX_SCHEMA_VERSION})")
    config = _strict_keys(
        top.get("config"),
        {"providerOrder", "providerConfigRules", "modelConfigRules", "defaultModelSelection"},
        "provider_config.config",
    )
    provider_order = config.get("providerOrder")
    if provider_order is not None:
        _need(_is_str_array(provider_order), "provider_config.config.providerOrder",
              "needs non-empty strings")
    provider_rules = _strict_keys(
        config.get("providerConfigRules"), {"providerRules"},
        "provider_config.config.providerConfigRules",
    ).get("providerRules")
    _need(isinstance(provider_rules, list),
          "provider_config.config.providerConfigRules.providerRules", "needs a list")
    providers: dict[str, dict[str, Any]] = {}
    for index, rule in enumerate(provider_rules):
        decoded = _decode_provider_rule(
            rule, f"provider_config.config.providerConfigRules.providerRules[{index}]",
            personal=True,
        )
        _need(decoded["providerId"] not in providers, "provider_config",
              f"declares provider {decoded['providerId']!r} twice")
        providers[decoded["providerId"]] = decoded
    model_rules = _strict_keys(
        config.get("modelConfigRules"),
        {"providerModelRules", "manualProviderModelRules"},
        "provider_config.config.modelConfigRules",
    )
    typed_rules: list[dict[str, Any]] = []
    exact_ids: set[tuple[str, str]] = set()
    for key, rtype, manual in (
        ("providerModelRules", "provider-model", False),
        ("manualProviderModelRules", "manual-provider-model", True),
    ):
        entries = model_rules.get(key)
        _need(isinstance(entries, list), f"provider_config.config.modelConfigRules.{key}",
              "needs a list")
        for index, rule in enumerate(entries):
            decoded = _decode_exact_model_rule(
                rule, f"provider_config.config.modelConfigRules.{key}[{index}]",
                manual=manual,
            )
            pair = (decoded["providerId"], decoded["modelId"])
            _need(not manual or pair not in exact_ids, "provider_config.config.modelConfigRules",
                  f"declares {pair!r} smart and manual at once")
            exact_ids.add(pair)
            typed_rules.append({**decoded, "type": rtype})
    selection = config.get("defaultModelSelection")
    return {
        "providers": providers,
        "model_rules": typed_rules,
        "provider_order": provider_order or [],
        "default_selection": (
            _check_selection_shape(selection) if selection is not None else None
        ),
    }


def _decode_template_rule(rule: Any, path: str) -> dict[str, Any]:
    """jCr: a built-in template — api-key access without the key itself."""
    rule = _strict_keys(rule, {"templateId", "templateNameMap", "config"}, path)
    _need(_is_str_min1(rule.get("templateId")), path, "needs a non-empty templateId")
    names = _strict_keys(rule.get("templateNameMap"), {"zh-CN", "en-US"}, f"{path}.templateNameMap")
    for key, item in names.items():
        _need(_is_str_min1(item), f"{path}.templateNameMap.{key}", "needs a string")
    config = _strict_keys(
        rule.get("config"), {"logo", "access", "api", "builtinModelIds"}, f"{path}.config"
    )
    logo = config.get("logo")
    if logo is not None:
        logo = _strict_keys(logo, _LOGO_KEYS, f"{path}.config.logo")
        _need(logo.get("type") == "builtin" and _is_str_min1(logo.get("key")),
              f"{path}.config.logo", "needs a builtin logo key")
    access = config.get("access")
    if access is not None:
        access = _strict_keys(
            access, {"type", "apiKeyManagementUrl"}, f"{path}.config.access"
        )
        access_type = access.get("type")
        _need(isinstance(access_type, str) and access_type in _API_KEY_ACCESS_TYPES,
              f"{path}.config.access.type", "needs an api-key access type")
        if access.get("apiKeyManagementUrl") is not None:
            _need(isinstance(access["apiKeyManagementUrl"], str),
                  f"{path}.config.access.apiKeyManagementUrl", "needs a string")
    _check_api_config(config.get("api"), f"{path}.config.api")
    if config.get("builtinModelIds") is not None:
        _need(_is_native_trimmed_str_array(config["builtinModelIds"]),
              f"{path}.config.builtinModelIds", "needs non-empty strings")
        config["builtinModelIds"] = [
            _native_trim(item) for item in config["builtinModelIds"]
        ]
    return rule


def _decode_builtin_release(data: Any) -> dict[str, Any]:
    """F_e/Zxs + UCr/Hst: the installed built-in provider registry."""
    top = _strict_keys(data, {"schemaVersion", "revision", "config"}, "zcode-builtin")
    _need(_is_nonnegative_int(top.get("schemaVersion")), "zcode-builtin.schemaVersion",
          "needs a non-negative integer")
    _need(top.get("schemaVersion") == MAX_SCHEMA_VERSION, "zcode-builtin.schemaVersion",
          f"must be {MAX_SCHEMA_VERSION}")
    _need(_is_nonnegative_int(top.get("revision")), "zcode-builtin.revision",
          "needs a non-negative integer")
    config = _strict_keys(top.get("config"), {"providerConfigRules", "modelConfigRules"},
                          "zcode-builtin.config")
    rules = _strict_keys(config.get("providerConfigRules"), {"templateRules", "providerRules"},
                         "zcode-builtin.config.providerConfigRules")
    providers: dict[str, dict[str, Any]] = {}
    _need(isinstance(rules.get("providerRules"), list),
          "zcode-builtin.config.providerConfigRules.providerRules", "needs a list")
    _need(isinstance(rules.get("templateRules"), list),
          "zcode-builtin.config.providerConfigRules.templateRules", "needs a list")
    for index, rule in enumerate(rules["providerRules"]):
        decoded = _decode_provider_rule(
            rule, f"zcode-builtin.config.providerConfigRules.providerRules[{index}]",
            personal=False,
        )
        _need(decoded["providerId"] not in providers, "zcode-builtin",
              f"declares provider {decoded['providerId']!r} twice")
        providers[decoded["providerId"]] = decoded
    templates: dict[str, dict[str, Any]] = {}
    for index, rule in enumerate(rules["templateRules"]):
        decoded = _decode_template_rule(
            rule, f"zcode-builtin.config.providerConfigRules.templateRules[{index}]"
        )
        _need(decoded["templateId"] not in templates, "zcode-builtin",
              f"declares template {decoded['templateId']!r} twice")
        templates[decoded["templateId"]] = decoded
    model_config = _strict_keys(
        config.get("modelConfigRules"),
        {"modelRules", "modelApiRules", "providerSiteRules", "templateModelRules",
         "builtinProviderModelRules"},
        "zcode-builtin.config.modelConfigRules",
    )
    typed_rules: list[dict[str, Any]] = []
    # modelMatch/apiTypeMatch/baseUrlMatch validity is a native RegExp
    # question; decode collects every (path, field, pattern) here and the
    # capability load validates the batch in one pass before the registry is
    # trusted — never a Python approximation of the vendor's grammar.
    pending_patterns: list[tuple[str, str, str]] = []
    for key, kwargs in (
        ("modelRules", {"api": False, "site": False}),
        ("modelApiRules", {"api": True, "site": False}),
        ("providerSiteRules", {"api": False, "site": True}),
    ):
        entries = model_config.get(key)
        _need(isinstance(entries, list), f"zcode-builtin.config.modelConfigRules.{key}",
              "needs a list")
        rtype = {"modelRules": "model", "modelApiRules": "model-api",
                 "providerSiteRules": "provider-site"}[key]
        for index, rule in enumerate(entries):
            typed_rules.append({
                **_decode_match_model_rule(
                    rule, f"zcode-builtin.config.modelConfigRules.{key}[{index}]",
                    pending=pending_patterns, **kwargs
                ),
                "type": rtype,
            })
    _need(isinstance(model_config.get("templateModelRules"), list),
          "zcode-builtin.config.modelConfigRules.templateModelRules", "needs a list")
    for index, rule in enumerate(model_config["templateModelRules"]):
        typed_rules.append({
            **_decode_template_model_rule(
                rule, f"zcode-builtin.config.modelConfigRules.templateModelRules[{index}]"
            ),
            "type": "template-model",
        })
    _need(isinstance(model_config.get("builtinProviderModelRules"), list),
          "zcode-builtin.config.modelConfigRules.builtinProviderModelRules",
          "needs a list")
    for index, rule in enumerate(model_config["builtinProviderModelRules"]):
        typed_rules.append({
            **_decode_exact_model_rule(
                rule,
                f"zcode-builtin.config.modelConfigRules.builtinProviderModelRules[{index}]",
                manual=False,
            ),
            "type": "provider-model",
        })
    return {
        "revision": top["revision"],
        "providers": providers,
        "templates": templates,
        "model_rules": typed_rules,
        "pending_patterns": pending_patterns,
    }


# --- overlay semantics (BT overlayValue/overlayConfig, KS/N8/Nq/D_e, $R) ----

def _overlay_config_struct(base: Any, over: Any, nested: set[str]) -> Any:
    """overlayConfig: an absent key keeps base; null replaces outright."""
    if over is None or base is None:
        return over
    out = dict(base)
    for key, value in over.items():
        if key in nested:
            out[key] = _overlay_config_struct(out.get(key), value, set())
        else:
            out[key] = value
    return out


def _access_overlay(base: Any, over: Any) -> Any:
    """Pxs: a different access type replaces the whole block."""
    if base is None or over is None:
        return over
    if base.get("type") != over.get("type"):
        return over
    merged = dict(base)
    merged.update(over)
    return merged


def _provider_config_overlay(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """KS.overlay: access is type-aware, api deep-merges, rest overlayValue."""
    out = dict(base)
    for key, value in over.items():
        if key == "access":
            out[key] = _access_overlay(out.get(key), value)
        elif key == "api":
            out[key] = _overlay_config_struct(out.get(key), value, set())
        else:
            out[key] = value
    return out


def _provider_rule_overlay(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """ProviderConfigMap.overlay: rule fields overlayValue, config merges."""
    return {
        "providerId": over["providerId"],
        "templateId": over["templateId"] if "templateId" in over else base.get("templateId"),
        "providerName": (
            over["providerName"] if "providerName" in over else base.get("providerName")
        ),
        "enabled": over["enabled"] if "enabled" in over else base.get("enabled"),
        "config": _provider_config_overlay(
            base.get("config") or {}, over.get("config") or {}
        ),
    }


def _model_config_overlay(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """$R.overlay: enabled overlayValue, properties/optionSpecs overlayConfig."""
    out = dict(base)
    if "enabled" in over:
        out["enabled"] = over["enabled"]
    if "properties" in over:
        out["properties"] = _overlay_config_struct(
            out.get("properties"), over["properties"], {"inputFormat", "outputFormat"}
        )
    if "optionSpecs" in over:
        out["optionSpecs"] = _overlay_config_struct(
            out.get("optionSpecs"), over["optionSpecs"], {"reasoningLevel", "maxOutputTokens"}
        )
    return out


# The fields M8 declares manual-editable — the set ACr clears from the
# accumulated config before the manual rule's own config overlays it.
_MANUAL_CLEAR_PROPERTIES = {
    "contextWindow", "supportsJsonSchemaOutput",
    "supportsNativeWebSearch", "supportsMidConversationSystem",
}


def _manual_clear(merged: dict[str, Any]) -> dict[str, Any]:
    """ACr: RCr(M8.omit({enabled}), merged) — a manual-provider-model rule
    clears only the manual-editable fields of the accumulated config and
    preserves the complement: enabled, the tool-schema/output/tool-call flags,
    text/audio input formats and the maxOutputTokens map stay until the manual
    rule's own config replaces the editable subset."""
    kept: dict[str, Any] = {}
    for key, value in merged.items():
        if key == "properties":
            if not isinstance(value, dict):
                continue
            properties = {}
            for pkey, pvalue in value.items():
                if pkey in _MANUAL_CLEAR_PROPERTIES:
                    continue
                if pkey == "inputFormat":
                    if not isinstance(pvalue, dict):
                        continue
                    formats = {
                        fkey: fvalue for fkey, fvalue in pvalue.items()
                        if fkey not in _MANUAL_INPUT_FORMAT_KEYS
                    }
                    if formats:
                        properties["inputFormat"] = formats
                    continue
                properties[pkey] = pvalue
            if properties:
                kept["properties"] = properties
        elif key == "optionSpecs":
            if not isinstance(value, dict):
                continue
            specs = {}
            for skey, svalue in value.items():
                if skey == "reasoningLevel":
                    if not isinstance(svalue, dict):
                        continue
                    level = {
                        lkey: lvalue for lkey, lvalue in svalue.items()
                        if lkey not in {"values", "map"}
                    }
                    if level:
                        specs["reasoningLevel"] = level
                    continue
                if skey == "maxOutputTokens":
                    if not isinstance(svalue, dict):
                        continue
                    limit = {lkey: lvalue for lkey, lvalue in svalue.items()
                             if lkey != "max"}
                    if limit:
                        specs["maxOutputTokens"] = limit
                    continue
                specs[skey] = svalue
            if specs:
                kept["optionSpecs"] = specs
        else:
            # enabled and every non-M8 key survive untouched.
            kept[key] = value
    return kept


_NATIVE_FACTS_TIMEOUT = 15  # seconds — a bounded local facts pass
# Bounded payloads only: a hostile or pathological registry can grow the
# batch, never a subprocess or a regex compile beyond these caps.
_NATIVE_FACTS_MAX_URLS = 512
_NATIVE_FACTS_MAX_REGEXES = 8192
_NATIVE_FACTS_MAX_CHARS = 1 << 20

# Cxs + Ccn, literally: the vendor's own new URL() semantics — the parser
# z.string().url() uses for decode-level URL fields, qst uses for the
# completeness baseUrl, and provider-site rules key their normalization on —
# and the vendor's own RegExp primitive,
# new RegExp(`^(?:${pattern})$`, insensitive ? "i" : undefined).test(value),
# used verbatim for modelMatch/apiTypeMatch/baseUrlMatch compile validity
# AND matching. Python's re is neither grammar: it admits (?P<x>…) native
# rejects, rejects (?<x>…) native accepts, and folds case/Unicode digits
# native does not (K, \d). One bounded batched pass per question batch; the
# helper runs no network and sees no secrets — inputs travel only through
# stdin and nothing echoes payloads into problems or logs.
_NATIVE_FACTS_JS = r"""
'use strict';
const fs = require('fs');
function out(o){process.stdout.write(JSON.stringify(o));process.exit(0)}
process.on('uncaughtException',()=>out({error:'internal'}));
let input;try{input=JSON.parse(fs.readFileSync(0,'utf8'))}catch(e){out({error:'input'})}
const urls = {};
for (const value of input.urls||[]) {
  try { const url=new URL(value); const suffix=`${url.search}${url.hash}`;
  const serialized=url.toString(); const prefix=suffix.length===0?serialized:
  serialized.slice(0,-suffix.length);
  urls[value]={valid:true,normalized:prefix.replace(/\/+$/,"")+suffix};
  } catch { urls[value]={valid:false,normalized:null}; }
}
const regexes = [];
for (const query of input.regexes||[]) {
  try {
    const re = new RegExp(`^(?:${query.pattern})$`, query.i ? 'i' : undefined);
    regexes.push({valid: true, match: query.value === null ? null : re.test(query.value)});
  } catch { regexes.push({valid: false, match: null}); }
}
out({urls, regexes});
"""


def _native_facts_batch(
    env: dict[str, str],
    urls: list[str],
    regexes: list[tuple[str, str | None, bool]],
) -> tuple[dict[str, str | None], list[dict[str, Any]]]:
    """(url->normalized-or-None, aligned regex verdicts) in one Node pass.

    new URL() is the only URL validity the native decoder and the
    completeness view accept; new RegExp(wrapped, flag) is the only
    compile/match the vendor's Vst/Ccn accept. A missing runtime, a failed
    helper or malformed output is a controlled unknown — admission refuses
    rather than approximating WHATWG or JavaScript semantics in Python.
    """
    if len(urls) > _NATIVE_FACTS_MAX_URLS or len(regexes) > _NATIVE_FACTS_MAX_REGEXES:
        raise _ConfigError("native facts payload exceeds the bounded batch")
    if (
        sum(len(url) for url in urls)
        + sum(len(pattern) + len(value or "") for pattern, value, _ in regexes)
        > _NATIVE_FACTS_MAX_CHARS
    ):
        raise _ConfigError("native facts payload exceeds the bounded batch")
    node = shutil.which("node", path=env.get("PATH"))
    if node is None:
        raise _ConfigError(
            "a `node` runtime is required to verify the provider registry's "
            "native URL and regex fields"
        )
    try:
        proc = subprocess.run(
            [node, "-e", _NATIVE_FACTS_JS],
            input=json.dumps({
                "urls": urls,
                "regexes": [
                    {"pattern": pattern, "value": value, "i": insensitive}
                    for pattern, value, insensitive in regexes
                ],
            }),
            env=env, capture_output=True,
            text=True, check=False, timeout=_NATIVE_FACTS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _ConfigError("the native facts helper failed to run") from exc
    if proc.returncode != 0:
        raise _ConfigError("the native facts helper did not finish")
    try:
        verdict = json.loads(proc.stdout)
    except ValueError as exc:
        raise _ConfigError("the native facts helper returned unreadable output") from exc
    url_facts = verdict.get("urls") if isinstance(verdict, dict) else None
    regex_facts = verdict.get("regexes") if isinstance(verdict, dict) else None
    if (
        not isinstance(url_facts, dict)
        or any(not isinstance(item, dict) for item in url_facts.values())
        or not isinstance(regex_facts, list)
        or len(regex_facts) != len(regexes)
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("valid"), bool)
            or item.get("match") not in {True, False, None}
            for item in regex_facts
        )
    ):
        raise _ConfigError("the native facts helper returned malformed output")
    urls_normalized = {
        url: (fact.get("normalized") if fact.get("valid") is True else None)
        for url, fact in url_facts.items()
    }
    return urls_normalized, regex_facts


def _url_facts_batch(env: dict[str, str], urls: list[str]) -> dict[str, str | None]:
    """{url: normalized-or-None} from the batched native URL facts pass."""
    return _native_facts_batch(env, urls, [])[0]


def _regex_validity_batch(
    env: dict[str, str], patterns: list[str]
) -> dict[str, bool]:
    """{pattern: compiles} — the vendor's decode-time RegExp gate, verbatim."""
    verdicts = _native_facts_batch(
        env, [], [(pattern, None, False) for pattern in patterns]
    )[1]
    return {
        pattern: verdict["valid"] is True
        for pattern, verdict in zip(patterns, verdicts, strict=True)
    }


def _regex_match_facts_batch(
    env: dict[str, str], queries: list[tuple[str, str, bool]]
) -> dict[tuple[str, str, bool], bool]:
    """{(pattern, value, insensitive): full-match} — Ccn verdicts verbatim.

    An invalid pattern answers False like the vendor: it never reaches
    matching because its own decode gate refused first.
    """
    verdicts = _native_facts_batch(env, [], queries)[1]
    return {
        (pattern, value, insensitive): (
            verdict["valid"] is True and verdict["match"] is True
        )
        for (pattern, value, insensitive), verdict in zip(queries, verdicts, strict=True)
    }


def _regex_fact(
    facts: dict[tuple[str, str, bool], bool],
    pattern: Any,
    value: Any,
    insensitive: bool,
) -> bool:
    """The batched Ccn verdict for one full-match question.

    A non-string pattern or value can never match. A missing fact means the
    batched pass was never asked this question — fail closed, never a
    silent substitute for the vendor's regex primitive.
    """
    if not isinstance(pattern, str) or not isinstance(value, str):
        return False
    verdict = facts.get((pattern, value, insensitive))
    if verdict is None:
        raise _ConfigError(
            "native regex facts are unavailable for a modelMatch rule"
        )
    return verdict


def _url_check_requests(
    builtin: dict[str, Any], personal: dict[str, Any]
) -> list[tuple[str, str]]:
    """(path, url) fields the vendor decode gates on literal new URL().

    z.string().url() at decode time: the built-in registry's provider and
    template api.baseUrl plus every api-key apiKeyManagementUrl — personal
    included. A personal api.baseUrl is absent on purpose: MCr accepts any
    string there, and only the merged completeness view (qst) validates it.
    """
    pending: list[tuple[str, str]] = []

    def collect(config: dict[str, Any], path: str, *, api: bool) -> None:
        access = config.get("access")
        if isinstance(access, dict) and isinstance(
            access.get("apiKeyManagementUrl"), str
        ):
            pending.append(
                (f"{path}.access.apiKeyManagementUrl",
                 access["apiKeyManagementUrl"])
            )
        if api:
            api_block = config.get("api")
            if isinstance(api_block, dict) and isinstance(
                api_block.get("baseUrl"), str
            ):
                pending.append((f"{path}.api.baseUrl", api_block["baseUrl"]))

    for provider_id, rule in builtin["providers"].items():
        collect(rule.get("config") or {}, f"providers.{provider_id}.config", api=True)
    for template_id, rule in builtin["templates"].items():
        collect(rule.get("config") or {}, f"templates.{template_id}.config", api=True)
    for provider_id, rule in personal["providers"].items():
        collect(rule.get("config") or {}, f"providers.{provider_id}.config", api=False)
    return pending


def _unique(items: Any) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items or []:
        if isinstance(item, str) and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _member_order(builtin_ids: Any, personal_ids: Any, model_order: Any) -> list[str]:
    """M_e: membership = builtin ids then personal ids, ordered by modelOrder.

    The id lists arrive already normalized (Acn trims each id at config
    decode); the order below is the ordered deduplication native applies.
    """
    builtin = _unique(builtin_ids)
    builtin_set = set(builtin)
    personal = [item for item in _unique(personal_ids) if item not in builtin_set]
    have = builtin_set | set(personal)
    ordered = [item for item in _unique(model_order) if item in have]
    ordered_set = set(ordered)
    return (
        [item for item in builtin if item not in ordered_set]
        + ordered
        + [item for item in personal if item not in ordered_set]
    )


def _resolve_model_config(
    rules: list[dict[str, Any]],
    provider_id: str,
    template_id: Any,
    model_id: str,
    api_type: Any,
    normalized_base: str | None,
    regex_facts: dict[tuple[str, str, bool], bool],
) -> dict[str, Any]:
    """ModelConfigRules.resolve: ordered overlays ending in exact rules.

    Every match below is the batched native RegExp verdict — the same Ccn
    new RegExp(`^(?:pattern)$`, flag).test(value) the vendor resolver runs —
    never Python's re, whose case fold and Unicode classes disagree.
    """
    merged: dict[str, Any] = {}
    for rule in rules:
        rtype = rule["type"]
        if rtype in {"provider-model", "manual-provider-model"}:
            if rule.get("providerId") != provider_id or rule.get("modelId") != model_id:
                continue
            if rtype == "manual-provider-model":
                merged = _manual_clear(merged)
            merged = _model_config_overlay(merged, rule.get("config") or {})
            continue
        if rtype == "template-model":
            if rule.get("templateId") == template_id and rule.get("modelId") == model_id:
                merged = _model_config_overlay(merged, rule.get("config") or {})
            continue
        if not _regex_fact(regex_facts, rule.get("modelMatch"), model_id, True):
            continue
        if rtype in {"model-api", "provider-site"}:
            api_match = rule.get("apiTypeMatch")
            if api_match is not None and (
                not isinstance(api_type, str)
                or not _regex_fact(regex_facts, api_match, api_type, False)
            ):
                continue
        if rtype == "provider-site" and (
            normalized_base is None
            or not _regex_fact(regex_facts, rule.get("baseUrlMatch"), normalized_base, False)
        ):
            continue
        merged = _model_config_overlay(merged, rule.get("config") or {})
    return merged


# --- completeness validation (wD over NCr / Oq) ----------------------------

def _provider_config_issues(
    config: dict[str, Any], path: str, url_facts: dict[str, str | None]
) -> list[str]:
    """NCr completeness: group, a complete access block and a complete api.

    Enum membership is type-checked before the closed-schema sets — a list
    or object where a string belongs is a missing field, never a crash.
    qst gates baseUrl on the vendor's own z.string().url() — literal
    new URL() validity from the same batched facts site rules normalize with.
    """
    issues: list[str] = []
    group = config.get("group")
    if not isinstance(group, str) or group not in _PROVIDER_GROUPS:
        issues.append(f"{path}.group required-field-missing")
    access = config.get("access")
    if not isinstance(access, dict):
        issues.append(f"{path}.access required-field-missing")
    elif isinstance(access.get("type"), str) and access["type"] in _API_KEY_ACCESS_TYPES:
        if not _is_str_min1(access.get("apiKey")):
            issues.append(f"{path}.access.apiKey required-field-missing")
    elif access.get("type") == "zhipu-account":
        account_type = access.get("accountType")
        if not isinstance(account_type, str) or account_type not in {"zai", "bigmodel"}:
            issues.append(f"{path}.access.accountType required-field-missing")
        mode = access.get("mode")
        if not isinstance(mode, str) or mode not in _ACCOUNT_MODES:
            issues.append(f"{path}.access.mode required-field-missing")
        if not isinstance(access.get("entitled"), bool):
            issues.append(f"{path}.access.entitled required-field-missing")
    else:
        issues.append(f"{path}.access.type required-field-missing")
    api = config.get("api")
    if not isinstance(api, dict):
        issues.append(f"{path}.api required-field-missing")
    else:
        api_type = api.get("type")
        if not isinstance(api_type, str) or api_type not in _API_TYPES:
            issues.append(f"{path}.api.type required-field-missing")
        base_url = api.get("baseUrl")
        if not _is_str_min1(base_url):
            issues.append(f"{path}.api.baseUrl required-field-missing")
        elif url_facts.get(base_url) is None:
            issues.append(f"{path}.api.baseUrl invalid-url")
        if api.get("headers") is not None and not _is_record_of_str(api["headers"]):
            issues.append(f"{path}.api.headers invalid-config")
    return issues


def _model_config_issues(config: dict[str, Any], path: str) -> list[str]:
    """Oq completeness: enabled plus full properties and option specs."""
    issues: list[str] = []
    if not isinstance(config.get("enabled"), bool):
        issues.append(f"{path}.enabled required-field-missing")
    properties = config.get("properties")
    if not isinstance(properties, dict):
        issues.append(f"{path}.properties required-field-missing")
    else:
        if not isinstance(properties.get("requiresMfjsToolSchema"), bool):
            issues.append(f"{path}.properties.requiresMfjsToolSchema required-field-missing")
        if not _is_positive_int(properties.get("contextWindow")):
            issues.append(f"{path}.properties.contextWindow required-field-missing")
        formats = properties.get("inputFormat")
        if not isinstance(formats, dict):
            issues.append(f"{path}.properties.inputFormat required-field-missing")
        else:
            for key in _INPUT_FORMAT_KEYS:
                if not isinstance(formats.get(key), bool):
                    issues.append(f"{path}.properties.inputFormat.{key} required-field-missing")
        output = properties.get("outputFormat")
        if not isinstance(output, dict) or not isinstance(output.get("supportsText"), bool):
            issues.append(f"{path}.properties.outputFormat required-field-missing")
        for key in ("supportsToolCall", "supportsJsonSchemaOutput",
                    "supportsNativeWebSearch", "supportsMidConversationSystem"):
            if not isinstance(properties.get(key), bool):
                issues.append(f"{path}.properties.{key} required-field-missing")
    specs = config.get("optionSpecs")
    if not isinstance(specs, dict):
        issues.append(f"{path}.optionSpecs required-field-missing")
    else:
        level = specs.get("reasoningLevel")
        if not isinstance(level, dict):
            issues.append(f"{path}.optionSpecs.reasoningLevel required-field-missing")
        else:
            values = level.get("values")
            if not (_is_str_array(values) and len(set(values)) == len(values)):
                issues.append(
                    f"{path}.optionSpecs.reasoningLevel.values invalid-option-spec"
                )
            if not _is_option_map(level.get("map"), "reasoningLevel"):
                issues.append(f"{path}.optionSpecs.reasoningLevel.map invalid-option-spec")
        limit = specs.get("maxOutputTokens")
        if not isinstance(limit, dict):
            issues.append(f"{path}.optionSpecs.maxOutputTokens required-field-missing")
        else:
            if not _is_positive_int(limit.get("max")):
                issues.append(f"{path}.optionSpecs.maxOutputTokens.max invalid-option-spec")
            if not _is_option_map(limit.get("map"), "maxOutputTokens"):
                issues.append(f"{path}.optionSpecs.maxOutputTokens.map invalid-option-spec")
    return issues


# --- standalone account catalog and entitlement (zHn / qHn / Qst) ----------

def _account_catalog(builtin: dict[str, Any]) -> list[tuple[str, str]]:
    """(providerId, family) pairs the standalone runtime may carry: zhipu-account
    providers restricted to individual-coding-plan mode with an accountType and
    a non-empty builtin model list (zHn)."""
    catalog: list[tuple[str, str]] = []
    for provider_id, rule in builtin["providers"].items():
        config = rule.get("config") or {}
        access = config.get("access") or {}
        first_model = next(
            (item for item in config.get("builtinModelIds") or []
             if _is_native_trimmed_min1(item)),
            None,
        )
        if (
            access.get("type") == "zhipu-account"
            and access.get("mode") == "individual-coding-plan"
            and access.get("accountType")
            and first_model
        ):
            catalog.append((provider_id, access["accountType"]))
    return catalog


def _js_uri_component(value: str) -> str:
    """encodeURIComponent: the manual account credential key embeds the identity."""
    return urllib.parse.quote(value, safe="~!*'()-._")


# --- managed credential store reader (OPn/u + lA + qHn) --------------------
#
# The vendor's portable store format, verified against the installed
# bundle (pAo/fAo/OPn/u/SSt): records in credentials.json are either
# plaintext or `enc:v2:<mode>:<fingerprint>:<nonce>.<tag>.<ciphertext>`;
# the managed key is SHA-256 of the credential-secret bytes (exact UTF-8,
# 32..4096 bytes, no trim), its fingerprint SHA-256(key).hex[:24], and the
# payload AES-256-GCM with a 12-byte nonce and 16-byte tag, base64url.
# The reader authenticates and decrypts ONLY the records qHn selects —
# catalog identity, auth-source, then the exact manual or OAuth key — and
# returns readiness booleans. Decrypted material never leaves the
# subprocess; secrets travel only through inherited env/files, never argv.

_CREDENTIAL_READER_TIMEOUT = 15  # seconds — a bounded local decrypt
_CREDENTIAL_STORE_MAX = 4 * 1024 * 1024

_CREDENTIAL_READER_JS = r"""
'use strict';
const fs = require('fs'), crypto = require('crypto'), os = require('os');
function out(o){process.stdout.write(JSON.stringify(o));process.exit(0)}
process.on('uncaughtException',()=>out({error:'internal'}));
let input;try{input=JSON.parse(fs.readFileSync(0,'utf8'))}catch(e){out({error:'input'})}
const MX='unavailable',XCE='decrypt';
const fail=c=>Object.assign(new Error(c),{code:c});
const sha=v=>crypto.createHash('sha256').update(v).digest();
const KF=k=>crypto.createHash('sha256').update(k).digest('hex').slice(0,24);
function openV2(payload,key){
  const parts=payload.split('.');
  if(parts.length!==3||parts.some(p=>!/^[A-Za-z0-9_-]*$/.test(p)))throw fail(XCE);
  const b=parts.map(p=>Buffer.from(p,'base64url'));
  if(b.some(x=>x.length===0)||b[0].length!==12||b[1].length!==16)throw fail(XCE);
  try{
    const d=crypto.createDecipheriv('aes-256-gcm',key,b[0]);
    d.setAuthTag(b[1]);
    return Buffer.concat([d.update(b[2]),d.final()]).toString('utf8');
  }catch(e){throw fail(XCE)}
}
function legacyCandidates(secret){
  let user='unknown';try{user=os.userInfo().username}catch(e){}
  const fb=`zcode-credential-fallback:${os.platform()}:${os.homedir()}:${user}`;
  return[...new Set([secret||fb,((secret||'').trim())||fb,fb])].map(sha);
}
function managedSecret(file,fromEnv){
  let st;try{st=fs.statSync(file)}catch(e){
    if(!fromEnv&&e.code==='ENOENT')return undefined;
    return{error:'secret-stat'}}
  if(!st.isFile()||(!fromEnv&&process.platform!=='win32'&&(st.mode&63)!==0))
    return{error:'secret-mode'};
  let v;try{v=fs.readFileSync(file,'utf8')}catch(e){return{error:'secret-read'}}
  const b=Buffer.byteLength(v,'utf8');
  if(b<32||b>4096)return{error:'secret-size'};
  return{secret:v};
}
function resolveKey(raw){
  const s=process.env.ZCODE_CREDENTIAL_SECRET,f=process.env.ZCODE_CREDENTIAL_SECRET_FILE;
  if(s&&f)return{error:'config'};
  if(s)return{key:sha(s),source:'env',legacy:s};
  if(f){const m=managedSecret(f,true);if(!m||m.error)return m||{error:'secret-stat'};
    return{key:sha(m.secret),source:'env',legacy:m.secret}}
  let pin=null;
  try{pin=fs.readFileSync(input.sourcePath,'utf8')}catch(e){
    if(e.code!=='ENOENT')return{error:'source'}}
  if(pin!==null&&pin!=='os\n')return{error:'source-pin'};
  if(pin!==null||raw.includes('enc:v2:os:'))return{unknown:'os-managed'};
  const m=managedSecret(input.adjacentSecretPath,false);
  if(m&&m.error)return m;
  if(m)return{key:sha(m.secret),source:'env',legacy:m.secret};
  if(raw.includes('enc:v2:env:'))return{error:'secret-missing'};
  return{unknown:'os-keyring'};
}
function decryptRecord(v,key,source,legacy){
  if(v.startsWith('enc:v2:')){
    const p=v.slice(7).split(':');
    if(p.length!==3||!p[0]||!p[1]||!p[2]||!['os','env'].includes(p[0])
       ||!/^[a-f0-9]{24}$/.test(p[1]))throw fail(XCE);
    if(p[0]!==source||KF(key)!==p[1])throw fail(MX);
    return openV2(p[2],key);
  }
  if(v.startsWith('enc:')&&!v.startsWith('enc:v1:'))throw fail(XCE);
  if(v.startsWith('enc:v1:')){
    const payload=v.slice(7);
    for(const k of legacyCandidates(legacy)){try{return openV2(payload,k)}catch(e){}}
    throw fail(XCE);
  }
  return v;
}
let raw='';
try{raw=fs.readFileSync(input.credentialsPath,'utf8')}catch(e){
  if(e.code!=='ENOENT')out({error:'read'})}
let records;
try{
  const bytes=fs.readFileSync(input.credentialsPath);
  records=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes));
  if(!records||typeof records!=='object'||Array.isArray(records))throw 0;
  for(const v of Object.values(records))if(typeof v!=='string')throw 0;
}catch(e){
  if(e&&e.code==='ENOENT')records={};
  else out({error:'corrupt'});
}
const resolved=resolveKey(raw);
if(resolved.error)return out({error:resolved.error});
if(resolved.unknown)return out({unknown:resolved.unknown});
const{key,source,legacy}=resolved;
const values=Object.values(records);
if(values.some(v=>!v.startsWith('enc:v2:'))){
  for(const v of values){
    try{decryptRecord(v,key,source,legacy)}
    catch(e){if(e.code!==XCE)return out({error:e.code})}
  }
}
const load=k=>{
  const v=records[k];
  return v===undefined?null:decryptRecord(v,key,source,legacy);
};
const result={};
for(const{providerId,family}of input.providers){
  try{
    const pid=providerId.trim();
    const id=(load(`account-provider:${pid}:identity`)||'').trim();
    let entitled=false;
    if(id){
      const auth=load(`account-provider:${pid}:auth-source`);
      const keyName=auth==='manual'
        ?`account-provider:coding-plan:${pid}:account:${encodeURIComponent(id)}:api-key`
        :(family==='zai'?'oauth:zai:access_token':'oauth:bigmodel:access_token');
      const token=load(keyName);
      entitled=!!(token&&token.trim());
    }
    result[providerId]=entitled;
  }catch(e){return out({error:e.code===MX?'unavailable':'record'})}
}
out({providers:result});
"""


def _run_credential_reader(
    node: str,
    credential_path: Path,
    seed_dir: Path,
    env: dict[str, str],
    catalog: list[tuple[str, str]],
) -> tuple[dict[str, bool] | None, str | None] | None:
    """One bounded decrypt pass over the managed store, or None to fall back.

    Returns (verdict-per-provider, problem) like the caller contract. The
    subprocess receives only paths through stdin — records, secrets and
    decrypted values never leave it; the verdict is booleans or an
    honest unknown/error class.
    """
    payload = json.dumps({
        "credentialsPath": str(credential_path),
        "sourcePath": str(seed_dir / "credential-source"),
        "adjacentSecretPath": str(seed_dir / "credential-secret"),
        "providers": [
            {"providerId": provider_id, "family": family}
            for provider_id, family in catalog
        ],
    })
    try:
        proc = subprocess.run(
            [node, "-e", _CREDENTIAL_READER_JS],
            input=payload, env=env, capture_output=True, text=True,
            check=False, timeout=_CREDENTIAL_READER_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        verdict = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(verdict, dict):
        return None
    providers = verdict.get("providers")
    if isinstance(providers, dict):
        return (
            {provider_id: bool(providers.get(provider_id))
             for provider_id, _ in catalog},
            None,
        )
    if verdict.get("unknown"):
        return None, (
            "ZCode cannot verify the seed credential store: it is bound to a "
            f"mode this runner cannot read ({verdict['unknown']}); the managed "
            "portable store (enc:v2:env) is supported — re-login in the seed "
            "home with the managed credential-secret"
        )
    if verdict.get("error"):
        return None, (
            "ZCode cannot verify the seed credential store "
            f"({verdict['error']}); run `zcode login` in the seed home to "
            "repair the managed credentials"
        )
    return None


def _managed_secret_local(
    env: dict[str, str], seed_dir: Path, raw: str
) -> tuple[str, str]:
    """u(false) managed-secret resolution for the plaintext fallback path.

    Returns ("env", secret) when a portable secret resolves, else
    ("error"|"unknown", reason) mirroring the native refusal boundary —
    never the key material itself.
    """
    secret_env = env.get("ZCODE_CREDENTIAL_SECRET")
    file_env = env.get("ZCODE_CREDENTIAL_SECRET_FILE")
    if secret_env and file_env:
        return "error", "ZCODE_CREDENTIAL_SECRET and ZCODE_CREDENTIAL_SECRET_FILE are both set"
    if secret_env:
        return "env", secret_env
    if file_env:
        try:
            path = Path(file_env)
            secret = path.read_text(encoding="utf-8") if path.is_file() else None
        except OSError:
            secret = None
        if secret is None or not 32 <= len(secret.encode("utf-8")) <= 4096:
            return "error", "credential-secret file unreadable or outside the 32..4096 byte bound"
        return "env", secret
    try:
        pin = (seed_dir / "credential-source").read_text(encoding="utf-8")
    except FileNotFoundError:
        pin = None
    except OSError:
        return "error", "credential-source unreadable"
    if pin is not None and pin != "os\n":
        return "error", "unsupported credential-source pin"
    if pin is not None or "enc:v2:os:" in raw:
        return "unknown", "OS-managed credentials (credential-source pins os)"
    secret_path = seed_dir / "credential-secret"
    try:
        mode = secret_path.stat().st_mode
        import stat as _stat
        if not _stat.S_ISREG(mode):
            return "error", "credential-secret is not a file"
        if os.name != "nt" and mode & 0o77:
            return "error", "credential-secret must deny group/other access"
        secret = secret_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        secret = None
    except OSError:
        return "error", "credential-secret unreadable"
    if secret is not None:
        if not 32 <= len(secret.encode("utf-8")) <= 4096:
            return "error", "credential-secret outside the 32..4096 byte bound"
        return "env", secret
    if "enc:v2:env:" in raw:
        return "error", "env-encrypted records without a managed secret"
    return "unknown", "the OS key store"


def _plaintext_entitlement(
    catalog: list[tuple[str, str]], records: dict[str, str]
) -> dict[str, bool]:
    """qHn over already-plaintext records: identity, then auth-source,
    then the exact manual or OAuth token — presence mirrors decrypted
    non-blank."""
    entitled: dict[str, bool] = {}
    for provider_id, family in catalog:
        # String.trim() in the managed reader's JS — the ECMAScript set, not
        # Python's: the fallback path agrees with the decrypted verdict.
        pid = _native_trim(provider_id)
        ok = False
        identity = records.get(f"account-provider:{pid}:identity")
        if isinstance(identity, str) and _native_trim(identity):
            auth = records.get(f"account-provider:{pid}:auth-source")
            if auth == "manual":
                key_name = (
                    f"account-provider:coding-plan:{pid}:account:"
                    f"{_js_uri_component(_native_trim(identity))}:api-key"
                )
            else:
                key_name = (
                    "oauth:zai:access_token" if family == "zai"
                    else "oauth:bigmodel:access_token"
                )
            token = records.get(key_name)
            ok = bool(isinstance(token, str) and _native_trim(token))
        entitled[provider_id] = ok
    return entitled


def _credential_entitlement(
    credential_path: Path,
    seed_dir: Path,
    env: dict[str, str],
    catalog: list[tuple[str, str]],
) -> tuple[dict[str, bool] | None, str | None]:
    """(verdict-per-provider, problem): authenticate the store, decrypt the
    selected records, or refuse honestly."""
    try:
        size = credential_path.stat().st_size
    except FileNotFoundError:
        # wAo: ENOENT reads as an empty record — no identities, unentitled.
        return {provider_id: False for provider_id, _ in catalog}, None
    except OSError:
        return None, "the seed credential store is unreadable"
    if size > _CREDENTIAL_STORE_MAX:
        return None, "the seed credential store exceeds the managed size bound"
    node = shutil.which("node", path=env.get("PATH"))
    if node is not None:
        resolved = _run_credential_reader(
            node, credential_path, seed_dir, env, catalog
        )
        if resolved is not None:
            return resolved
    # No node runtime — the same u(false) semantics for stores that need
    # no decryption; anything encrypted refuses honestly instead of
    # trusting ciphertext presence.
    try:
        raw = credential_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, "the seed credential store is unreadable"
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "the seed credential store is corrupt; run `zcode login` in the seed home"
    if not isinstance(data, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in data.items()
    ):
        return None, "the seed credential store is malformed; run `zcode login` in the seed home"
    if any(value.startswith("enc:") for value in data.values()):
        return None, (
            "the seed credential store is encrypted and no `node` runtime is "
            "available to verify it; install Node.js or re-login in the seed home"
        )
    status, secret_or_reason = _managed_secret_local(env, seed_dir, raw)
    if status == "env":
        return _plaintext_entitlement(catalog, data), None
    if status == "error":
        return None, (
            "ZCode cannot verify the seed credential store "
            f"({secret_or_reason}); run `zcode login` in the seed home"
        )
    return None, (
        "ZCode cannot verify the seed credential store: it resolves through "
        f"{secret_or_reason}, outside the managed portable store this runner "
        "supports; re-login in the seed home with the managed credential-secret"
    )


def _account_overlay(
    builtin: dict[str, Any], seed_dir: Path, env: dict[str, str]
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """qHn: entitlement per catalog provider from the seed credential store.

    Each catalog provider is entitled only when its decrypted identity and
    the decrypted auth-source-selected token are present and non-blank —
    the manual key under the exact encodeURIComponent(identity) spelling
    for a 'manual' auth-source, the provider-family OAuth token otherwise.
    (overlay, problem): an unreadable, corrupt or unverifiable store fails
    closed with a problem, never an inferred entitlement.
    """
    catalog = _account_catalog(builtin)
    if not catalog:
        return {}, None
    verdict, problem = _credential_entitlement(
        seed_dir / "credentials.json", seed_dir, env, catalog
    )
    if problem is not None or verdict is None:
        return None, problem
    return {
        provider_id: {
            "config": {"access": {"type": "zhipu-account", "entitled": entitled}}
        }
        for provider_id, entitled in verdict.items()
    }, None


# --- the merged capability view (ProviderConfigResolver.resolve) -----------

def _capability_view(
    builtin: dict[str, Any],
    personal: dict[str, Any],
    account_overlay: dict[str, dict[str, Any]],
    env: dict[str, str],
) -> dict[str, Any]:
    """The resolved provider/model view, mirroring rat.resolve.

    Returns {merged: {pid: rule}, resolved: {pid: {...}}, registry: {pid: {...}}}.
    `merged` is the effective rule per provider id (a.overlay(u)); `resolved`
    carries per-provider and per-model verdicts; `registry` mirrors
    registryProviders — providers the CLI can actually offer for selection.
    """
    templates = builtin["templates"]
    effective_builtin: dict[str, dict[str, Any]] = {}
    for provider_id, rule in builtin["providers"].items():
        config = rule.get("config") or {}
        overlay = account_overlay.get(provider_id)
        if overlay is not None:
            # tk.overlay on config-only entries: config merges, rule fields keep.
            config = _provider_config_overlay(config, overlay.get("config") or {})
        template_id = rule.get("templateId")
        template = templates.get(template_id) if template_id else None
        if template is not None:
            config = _provider_config_overlay(template.get("config") or {}, config)
        effective_builtin[provider_id] = {**rule, "config": config}
    effective_personal: dict[str, dict[str, Any]] = {}
    for provider_id, rule in personal["providers"].items():
        config = dict(rule.get("config") or {})
        if provider_id in effective_builtin:
            # withoutGroup: personal group never overrides a builtin family.
            config.pop("group", None)
        else:
            template_id = rule.get("templateId")
            template = templates.get(template_id) if template_id else None
            if template is not None:
                config = _provider_config_overlay(template.get("config") or {}, config)
        effective_personal[provider_id] = {**rule, "config": config}
    merged: dict[str, dict[str, Any]] = dict(effective_builtin)
    for provider_id, rule in effective_personal.items():
        if provider_id in merged:
            merged[provider_id] = _provider_rule_overlay(merged[provider_id], rule)
        else:
            merged[provider_id] = rule
    composed_rules = [*builtin["model_rules"], *personal["model_rules"]]
    pending = _url_check_requests(builtin, personal)
    bases = {
        (rule.get("config") or {}).get("api", {}).get("baseUrl")
        if isinstance((rule.get("config") or {}).get("api"), dict) else None
        for rule in merged.values()
    }
    # One batched literal-new-URL() pass per capability load answers every
    # URL question this load asks: decode-level .url() fields (pending),
    # the completeness baseUrl of every merged provider, and the normalized
    # keys provider-site rules match on — never a Python approximation.
    wanted = sorted(
        {url for _, url in pending}
        | {base for base in bases if isinstance(base, str)}
    )
    url_facts = _url_facts_batch(env, wanted) if wanted else {}
    for path, url in pending:
        _need(url_facts.get(url) is not None, path, "needs a URL")
    # The per-provider context resolve needs before any rule is evaluated —
    # members, the api type, the normalized base — plus every (pattern,
    # value, flag) question the match rules can ask of it. One bounded
    # native RegExp pass answers them all; a question never asked is a
    # fail-closed missing fact, not a substituted Python verdict.
    contexts: dict[str, tuple[list[str], Any, str | None]] = {}
    match_queries: set[tuple[str, str, bool]] = set()
    for provider_id, rule in merged.items():
        config = rule.get("config") or {}
        api = config.get("api") or {}
        api_type = api.get("type")
        base_url = api.get("baseUrl")
        normalized_base = (
            url_facts.get(base_url) if isinstance(base_url, str) else None
        )
        members = _member_order(
            config.get("builtinModelIds") or [],
            config.get("personalModelIds") or [],
            config.get("modelOrder") or [],
        )
        contexts[provider_id] = (members, api_type, normalized_base)
        for mrule in composed_rules:
            rtype = mrule["type"]
            if rtype not in {"model", "model-api", "provider-site"}:
                continue
            for member in members:
                match_queries.add((mrule["modelMatch"], member, True))
            api_match = mrule.get("apiTypeMatch")
            if (
                api_match is not None
                and rtype in {"model-api", "provider-site"}
                and isinstance(api_type, str)
            ):
                match_queries.add((api_match, api_type, False))
            if rtype == "provider-site" and normalized_base is not None:
                match_queries.add(
                    (mrule["baseUrlMatch"], normalized_base, False)
                )
    regex_facts = (
        _regex_match_facts_batch(env, sorted(match_queries))
        if match_queries else {}
    )
    resolved: dict[str, dict[str, Any]] = {}
    registry: dict[str, dict[str, Any]] = {}
    for provider_id, rule in merged.items():
        config = rule.get("config") or {}
        access = config.get("access") or {}
        provider_enabled = rule.get("enabled", True) is not False
        issues = _provider_config_issues(
            config, f"providers.{provider_id}", url_facts
        )
        template_id = rule.get("templateId")
        if template_id is not None and template_id not in templates:
            issues = [
                *issues,
                f"providers.{provider_id}.templateId missing-template {template_id!r}",
            ]
        members, api_type, normalized_base = contexts[provider_id]
        entitled = (
            access.get("type") != "zhipu-account" or access.get("entitled") is True
        )
        usable = provider_enabled and entitled and not issues
        models: dict[str, dict[str, Any]] = {}
        executable_ids: list[str] = []
        for model_id in members:
            resolved_model = _resolve_model_config(
                composed_rules, provider_id, template_id, model_id,
                api_type, normalized_base, regex_facts,
            )
            model_issues = _model_config_issues(
                resolved_model, f"providers.{provider_id}.models.{model_id}"
            )
            model_enabled = resolved_model.get("enabled") is True
            executable = usable and model_enabled and not model_issues
            selectable = executable and config.get("visibility") != "hidden"
            if executable:
                executable_ids.append(model_id)
            models[model_id] = {
                "config": resolved_model,
                "issues": model_issues,
                "enabled": model_enabled,
                "executable": executable,
                "selectable": selectable,
                "member": True,
            }
        resolved[provider_id] = {
            "rule": rule,
            "config": config,
            "enabled": provider_enabled,
            "entitled": entitled,
            "issues": issues,
            "usable": usable,
            "members": members,
            "models": models,
            "executable": executable_ids,
        }
        if not issues and executable_ids:
            registry[provider_id] = {
                "config": config,
                "models": {model_id: models[model_id]["config"]
                           for model_id in executable_ids},
            }
    return {"merged": merged, "resolved": resolved, "registry": registry}


# --- the admission check ----------------------------------------------------

BUILTIN_REGISTRY_PATH = (
    "/Applications/ZCode.app/Contents/Resources/config/provider/zcode-builtin.json"
)

# The only ZCODE_ variables allowed to cross from the caller into admission or
# the child process: transport settings and the one supported built-in
# bootstrap. Personal/bundled config files, credential secrets, storage and
# session overrides are caller state, never managed-mode inputs.
_ZCODE_TRANSPORT_VARS = {
    "ZCODE_HTTP_PROXY", "ZCODE_NO_PROXY", "ZCODE_AGENT_CA_CERT",
    "ZCODE_BASE_URL", "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE",
}


def _managed_inputs(env: dict[str, str], backend: dict[str, Any]) -> dict[str, Any]:
    """One pure projection of the caller environment into managed-run facts.

    Admission and run-home preparation consume exactly these facts: ordinary
    variables plus the supported transport set, the seed paths, and the single
    bootstrap native N4s honors — the explicit
    ZCODE_BUILTIN_PROVIDER_CONFIG_FILE, else the installed packaged asset.
    Native ignores a bare bundled-config override and derives its own
    personal/bundled state under the run home, so caller
    ZCODE_PERSONAL_PROVIDER_CONFIG_FILE /
    ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE / credential / storage /
    session variables are discarded here, for admission and runtime alike.
    Nothing in this function reads, writes, decrypts or spawns a process;
    the callers touch the named inputs themselves.
    """
    sanitized = {
        key: value
        for key, value in env.items()
        if not key.startswith("ZCODE_") or key in _ZCODE_TRANSPORT_VARS
    }
    explicit = env.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE")
    builtin_source = str(BUILTIN_REGISTRY_PATH)
    explicit_builtin = False
    bootstrap_problem = None
    if explicit is not None:
        candidate = explicit.strip()
        if candidate:
            explicit_builtin = True
            builtin_source = candidate
            sanitized["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = candidate
        else:
            sanitized.pop("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", None)
            bootstrap_problem = (
                "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE is set but blank; the "
                "managed run cannot choose the built-in provider registry — "
                "unset it or point it at the installed provider asset"
            )
    seed_home = zcode_seed_home(env, backend)
    return {
        "env": sanitized,
        "seed_home": seed_home,
        "seed_dir": seed_home / ".zcode" / "v2",
        "builtin_config_file": builtin_source,
        "explicit_builtin": explicit_builtin,
        "bootstrap_problem": bootstrap_problem,
    }


def _builtin_registry_data(
    inputs: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """(release data, problem) for the bootstrap the managed run resolves.

    N4s semantics: an explicit ZCODE_BUILTIN_PROVIDER_CONFIG_FILE is the
    bootstrap; otherwise the installed app's packaged asset is. An explicit
    but unreadable or malformed bootstrap refuses outright — a bad override
    never falls back to the packaged release.
    """
    explicit = inputs["explicit_builtin"]
    source = inputs["builtin_config_file"]
    try:
        data = _decode_json(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if explicit:
            return None, (
                "ZCode cannot read the configured built-in provider registry "
                f"({exc}); repair or unset ZCODE_BUILTIN_PROVIDER_CONFIG_FILE "
                "— an explicit override never falls back to the installed asset"
            )
        return None, (
            "ZCode cannot locate the installed built-in provider registry "
            f"({BUILTIN_REGISTRY_PATH} or the documented "
            "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE override); reinstall or "
            "update ZCode"
        )
    if not isinstance(data, dict):
        if explicit:
            return None, (
                "ZCode cannot read the configured built-in provider registry "
                "(it is not a JSON object); repair or unset "
                "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE — an explicit override "
                "never falls back to the installed asset"
            )
        return None, (
            "ZCode cannot locate the installed built-in provider registry "
            f"({BUILTIN_REGISTRY_PATH}); reinstall or update ZCode"
        )
    return data, None


def _load_capability(
    backend: dict[str, Any], env: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """(personal decode, capability view, first decode/setup problem)."""
    inputs = _managed_inputs(env, backend)
    if inputs["bootstrap_problem"]:
        return None, None, inputs["bootstrap_problem"]
    seed_dir = inputs["seed_dir"]
    managed_env = dict(inputs["env"])
    secret_path = seed_dir / "credential-secret"
    if secret_path.is_file():
        # The run home sets ZCODE_CREDENTIAL_SECRET_FILE to its copied seed
        # secret; admission resolves the same bytes under the seed namespace
        # so the checked key is always the one the child will use — a caller
        # ZCODE_CREDENTIAL_SECRET/_FILE is discarded for both.
        managed_env["ZCODE_CREDENTIAL_SECRET_FILE"] = str(secret_path)
    personal_path = seed_dir / "provider_config.json"
    try:
        data = _decode_json(personal_path.read_text(encoding="utf-8"))
        personal = _decode_personal_config(data)
    except (OSError, ValueError) as exc:
        return (
            None,
            None,
            (
                "ZCode cannot decode the managed-seed provider configuration "
                f"({exc}); run `zcode login` in the seed home and configure its "
                "model with ZCode's own configuration format"
            ),
        )
    builtin_data, problem = _builtin_registry_data(inputs)
    if builtin_data is None or problem is not None:
        return None, None, problem
    try:
        builtin = _decode_builtin_release(builtin_data)
        # Vst's compile gate is a native RegExp question: every pattern the
        # decode collected is compiled once here by the same wrapped
        # constructor the vendor runs — a Python-only grammar verdict would
        # silently admit or refuse a different registry than the CLI does.
        pending = builtin.pop("pending_patterns")
        if pending:
            validity = _regex_validity_batch(
                managed_env, [pattern for _, _, pattern in pending]
            )
            for path, field, pattern in pending:
                _need(validity[pattern], path, f"needs a valid {field}")
    except _ConfigError as exc:
        return (
            None,
            None,
            (
                "ZCode cannot decode the installed built-in provider registry "
                f"({exc}); the vendor bundle is outside what the installed CLI "
                "supports — reinstall or update ZCode"
            ),
        )
    overlay, problem = _account_overlay(builtin, seed_dir, managed_env)
    if problem is not None or overlay is None:
        return None, None, problem
    try:
        view = _capability_view(builtin, personal, overlay, managed_env)
    except _ConfigError as exc:
        return (
            None,
            None,
            (
                "ZCode cannot resolve the merged capability view "
                f"({exc}); the seed's model rules contradict the vendor "
                "schema — configure the model with ZCode's own format"
            ),
        )
    return personal, view, None


def zcode_setup_problem(backend: dict[str, Any]) -> str | None:
    if not backend.get("isolated_zcode_home"):
        return None
    env = _backend_env(backend)
    seed = zcode_seed_home(env, backend) / ".zcode" / "v2"
    missing = [name for name in ("provider_config.json", "credentials.json", "credential-secret")
               if not (seed / name).is_file()]
    if missing:
        return "ZCode managed login seed is incomplete; run `zcode login` in the seed home and configure its model"
    # a seed or registry the vendor decode refuses means
    # the CLI itself cannot boot — the backend is unusable, not merely one
    # selection. Kept cheap: local JSON + schema checks only, no probes.
    _, _, problem = _load_capability(backend, env)
    if problem:
        return problem
    return None


def _selection_targets(selection: dict[str, Any]) -> dict[str, str]:
    """Requested provider/model/effort values, verbatim and preflight-ready."""
    return {
        key: str(value)
        for key in ("provider", "model", "effort")
        if (value := selection.get(key)) is not None
    }


def _provider_refusal(
    view: dict[str, Any], provider_id: str
) -> tuple[str | None, str | None]:
    """Why a provider id cannot be selected, or (registry entry, None)."""
    if provider_id not in view["merged"]:
        return None, (
            f"ZCode selection names provider {provider_id!r}, which neither the "
            "installed built-in registry nor the seed configuration defines; choose "
            "an existing configured provider or configure the seed first"
        )
    resolved = view["resolved"][provider_id]
    config = resolved["config"]
    access = config.get("access") or {}
    if access.get("type") == "zhipu-account" and not resolved["entitled"]:
        catalog_modes = {"individual-coding-plan"}
        if access.get("mode") not in catalog_modes or not access.get("accountType"):
            return None, (
                f"ZCode selection names provider {provider_id!r} with account access "
                f"mode {access.get('mode')!r}; the installed standalone CLI records "
                "support for account access mode 'individual-coding-plan' only, so "
                "this selection is refused before dispatch instead of silently "
                "falling back"
            )
        return None, (
            f"ZCode selection names account provider {provider_id!r}, which the "
            "seed's credentials do not entitle; run `zcode login` in the seed "
            "home first (identity plus account token), never a fabricated "
            "readiness"
        )
    if not resolved["enabled"]:
        return None, (
            f"ZCode selection names provider {provider_id!r}, which the merged "
            "configuration marks disabled; it is unavailable to this runner"
        )
    if resolved["issues"]:
        return None, (
            f"ZCode selection names provider {provider_id!r} whose merged "
            "configuration is incomplete for standalone dispatch "
            f"({'; '.join(resolved['issues'][:4])}); complete the provider "
            "configuration with ZCode's own format, then re-login"
        )
    if provider_id not in view["registry"]:
        return None, (
            f"ZCode selection names provider {provider_id!r}, which has no "
            "executable model under the merged capability view; enable or "
            "complete a model in the seed's configuration"
        )
    if config.get("visibility") == "hidden":
        return None, (
            f"ZCode selection names provider {provider_id!r}, which the merged "
            "configuration marks hidden; it is unavailable to this runner"
        )
    return view["registry"][provider_id], None


def _model_refusal(
    view: dict[str, Any], provider_id: str, model_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Why a model id cannot be selected on an admitted provider, or config."""
    resolved = view["resolved"][provider_id]
    if model_id not in resolved["members"]:
        return None, (
            f"ZCode selection names model {model_id!r}, which neither the installed "
            f"built-in registry nor the seed configuration defines for provider "
            f"{provider_id!r}; choose a configured model or configure the seed's "
            "model list first"
        )
    model = resolved["models"][model_id]
    if not model["enabled"]:
        return None, (
            f"ZCode selection names model {model_id!r}, which the merged "
            "configuration marks disabled; it is unavailable to this runner"
        )
    if model["issues"]:
        return None, (
            f"ZCode selection names model {model_id!r} whose merged configuration "
            f"is incomplete ({'; '.join(model['issues'][:4])}); complete the model "
            "configuration with ZCode's own format"
        )
    if not model["executable"]:
        # Reachable only when the provider itself is unusable; the provider
        # refusal reported first. Keep the fall-through honest anyway.
        return None, (
            f"ZCode selection names model {model_id!r}, which is not executable "
            f"on provider {provider_id!r} under the merged capability view"
        )
    return model["config"], None


def zcode_selection_problem(
    backend: dict[str, Any], selection: dict[str, Any]
) -> str | None:
    """Admission preflight: is this merged selection natively selectable?

    Mirrors sat/Hxs/L_e on the resolved registry: the provider must be
    registry-listed (complete, enabled, entitled, executable models), not
    hidden, the model must be executable, and options.reasoningLevel must be
    one of the model's declared values — a missing level is not a verified
    choice either. Anything the native fallback would silently replace is an
    actionable refusal before dispatch. The same view validates initial
    launches and continuations, so drift either way refuses early.
    """
    if not backend.get("isolated_zcode_home"):
        return "ZCode selection requires the isolated managed-seed home"
    env = _backend_env(backend)
    _, view, problem = _load_capability(backend, env)
    if problem:
        return problem
    if "providerId" in selection or "modelId" in selection:
        # A full binding (a continuation's recorded launch selection): validate
        # exactly what the original launch ran, never the seed's current
        # default, which may have drifted.
        binding = json.loads(json.dumps(selection))
    else:
        binding = zcode_launch_binding(backend, selection)
    if binding is None:
        return (
            "ZCode selection cannot establish the launch binding: the seed's "
            "defaultModelSelection is missing or unreadable; configure the "
            "seed's model with ZCode's own configuration format, then re-login"
        )
    try:
        # Canonical decode: Wc-trimmed ids drive capability lookup and the
        # full binding alike.
        binding = _check_selection_shape(binding)
    except _ConfigError as exc:
        return f"ZCode selection is malformed for the vendor schema ({exc})"
    provider_id = binding["providerId"]
    model_id = binding["modelId"]
    _provider_entry, problem = _provider_refusal(view, provider_id)
    if problem:
        return problem
    model_config, problem = _model_refusal(view, provider_id, model_id)
    if problem:
        return problem
    options = binding.get("options")
    level = options.get("reasoningLevel") if isinstance(options, dict) else None
    if level is None:
        return (
            f"ZCode selection carries no native reasoning level for "
            f"{provider_id!r}/{model_id!r}; the installed selector would fall "
            "back to another model rather than honor it, so this launch is "
            "refused before dispatch"
        )
    values = (
        (model_config.get("optionSpecs") or {}).get("reasoningLevel") or {}
    ).get("values") or []
    if str(level) not in values:
        return (
            f"ZCode selection cannot verify native effort {str(level)!r} for "
            f"{provider_id!r}/{model_id!r}: the merged native capability view "
            f"declares values {values!r}, and an unverifiable or unsupported "
            "tier would be silently dropped by the native fallback; declare "
            "the model's reasoning tiers in the seed's model rules or drop "
            "--zcode-effort"
        )
    return None


def _requested_from_selection(selection: dict[str, Any]) -> dict[str, Any]:
    """The requested part of either selection shape, for binding assembly."""
    if "providerId" in selection or "modelId" in selection:
        # A full binding: no requested overrides left to merge.
        return {}
    return selection


# Bounded run-owned evidence: the retained provider configuration is small
# launch provenance, never a bulk store — anything larger is not evidence.
_RETAINED_CONFIG_MAX = 4 * 1024 * 1024


def _retained_evidence_text(path: Path) -> str | None:
    """Text of a bounded, identity-pinned regular evidence file, or None.

    Every component between the owned run home and the file is inspected
    WITHOUT following links — a symlinked directory or file, a special or
    oversized source, or an inode exchanged mid-read is refused BEFORE its
    content becomes binding evidence: the dev/ino/size/mtime identity
    observed before the read must be identical after it, the same no-follow
    barrier the session-identity capture and credential cleanup apply to
    the home and marker, extended to each evidence component.
    """
    try:
        for component in (path.parent.parent, path.parent):
            if not stat.S_ISDIR(os.lstat(component).st_mode):
                return None
        before = os.lstat(path)
        if (not stat.S_ISREG(before.st_mode)
                or before.st_size > _RETAINED_CONFIG_MAX):
            return None
        raw = path.read_bytes()
        after = os.lstat(path)
    except OSError:
        return None
    if len(raw) > _RETAINED_CONFIG_MAX or any(
        getattr(before, key) != getattr(after, key)
        for key in ("st_dev", "st_ino", "st_size", "st_mtime_ns")
    ):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def zcode_retained_binding(directory: Path) -> dict[str, Any] | None:
    """A complete launch binding recovered from run-owned evidence only.

    The run-owned provider configuration copy under the retained run home
    is the authoritative record of what the original dispatch ran: cleanup
    removes the credential namespace on finalize, so this evidence survives
    only when a run never finalized (crashed or detached mid-flight). It is
    still the only honest source beside the recorded zcode_binding — the
    seed's current default is never a substitute for what the launch bound.
    """
    home = directory / ZCODE_HOME_NAME
    marker = home / ".ai-task-owned"
    try:
        # Ownership-checked run-owned evidence only — the same barrier the
        # session-identity capture and credential cleanup use; an unowned or
        # symlinked home is never launch evidence.
        if (home.is_symlink() or marker.is_symlink() or not marker.is_file()
                or marker.read_text(encoding="utf-8") != "zcode-run-home-v1"):
            return None
    except OSError:
        return None
    path = home / ".zcode" / "v2" / "provider_config.json"
    text = _retained_evidence_text(path)
    if text is None:
        return None
    try:
        config = _decode_json(text)
    except ValueError:
        return None
    if not isinstance(config, dict):
        return None
    container = _selection_container(config)
    if container is None:
        return None
    selection = container.get("defaultModelSelection")
    if not isinstance(selection, dict):
        return None
    try:
        return _check_selection_shape(selection)
    except _ConfigError:
        return None


def zcode_binding_drift_problem(
    backend: dict[str, Any], binding: dict[str, Any]
) -> str | None:
    """Whether the CURRENT merged capability view still carries a binding.

    The same native-resolved validation as initial dispatch runs against the
    recorded binding: provider availability, account entitlement, model
    executability and the effort the binding inherits. An actual incompatible
    or unverifiable capability drift refuses before the continuation mutates
    the retained context; the ordinary changed-default case preserves
    the binding because the binding itself is what rebinds.
    """
    return zcode_selection_problem(backend, binding)


def zcode_launch_binding(
    backend: dict[str, Any], requested: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The full provider selection this launch will run with.

    Reads the SEED's decoded defaultModelSelection and applies the requested
    overrides, returning a complete selection object. A seed the vendor decode
    refuses returns None — the caller's refusal path reports it.
    """
    env = _backend_env(backend)
    seed_config = (
        zcode_seed_home(env, backend) / ".zcode" / "v2" / "provider_config.json"
    )
    try:
        data = _decode_json(seed_config.read_text(encoding="utf-8"))
        personal = _decode_personal_config(data)
    except (OSError, ValueError):
        return None
    base = personal["default_selection"]
    if base is None:
        return None
    binding = json.loads(json.dumps(base))  # a private deep copy
    targets = _selection_targets(requested or {})
    if targets.get("provider"):
        provider = targets["provider"]
        # Bind the id the way the merged configuration names it: the CLI
        # reports account providers with an "account:" prefix while a
        # configuration may name the same provider without it; the wholesale
        # rebind carries the configured spelling for the vendor lookup to match.
        if provider not in personal["providers"]:
            for candidate in (provider, f"account:{provider}",
                              provider.removeprefix("account:")):
                if candidate in personal["providers"]:
                    provider = candidate
                    break
        binding["providerId"] = provider
    if targets.get("model"):
        binding["modelId"] = targets["model"]
    if targets.get("effort"):
        options = binding.setdefault("options", {})
        if isinstance(options, dict):
            options["reasoningLevel"] = targets["effort"]
    try:
        # The binding records the canonical values the native decode trims to,
        # so the recorded selection and the run-config write agree with the
        # capability lookup that admitted them.
        return _check_selection_shape(binding)
    except _ConfigError:
        return None


def _selection_container(config: dict[str, Any]) -> dict[str, Any] | None:
    """The provider-config object that carries defaultModelSelection.
    """
    nested = config.get("config")
    if isinstance(nested, dict):
        return nested
    return config


def _configured_provider_ids(container: dict[str, Any]) -> set[str] | None:
    """Provider ids the personal configuration defines, or None.

    Used by the write path only: an account:-prefixed flag id is normalized to
    the spelling this configuration declares when exactly one exists.
    """
    rules = container.get("providerConfigRules")
    if not isinstance(rules, dict):
        return None
    provider_rules = rules.get("providerRules")
    if not isinstance(provider_rules, list):
        return None
    ids: set[str] = set()
    for rule in provider_rules:
        if isinstance(rule, dict) and isinstance(rule.get("providerId"), str):
            ids.add(rule["providerId"])
    return ids or None


def _apply_zcode_selection(target: Path, selection: dict[str, Any]) -> None:
    """Write the per-invocation selection into the RUN-OWNED provider config.

    Two shapes arrive here. A REQUESTED selection (``provider``/``model``/
    ``effort`` keys) merges into the seed's own defaultModelSelection at the
    vendor's field names. A BINDING selection (``providerId``/``modelId``/
    ``options`` keys) replaces the node wholesale: the resumed session
    launches with exactly the selection the original launch ran, whatever the
    seed carries now. The seed stays byte-identical either way.
    """
    path = target / "provider_config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"ZCode selection cannot read the run provider configuration: {exc}"
        ) from exc
    if not isinstance(config, dict):
        raise TypeError("ZCode selection expects a JSON object provider configuration")
    container = _selection_container(config)
    if container is None:
        raise ValueError(
            "ZCode selection expects a settings object in the provider configuration"
        )
    if "providerId" in selection or "modelId" in selection:
        # A full binding: rebind exactly what the original launch ran,
        # wholesale — the recorded selection is complete evidence on its own
        # and must not depend on the copied configuration still carrying a
        # defaultModelSelection (the seed's default is optional and can be
        # removed after the launch).
        container["defaultModelSelection"] = json.loads(json.dumps(selection))
    else:
        selected = container.get("defaultModelSelection")
        if not isinstance(selected, dict):
            raise TypeError(
                "ZCode selection requires a defaultModelSelection in the provider "
                "configuration; configure the seed's model with ZCode's own "
                "configuration format, then re-login"
            )
        targets = _selection_targets(selection)
        if targets.get("provider"):
            provider = targets["provider"]
            # Write the id the way this configuration names it: the CLI reports
            # account providers with an "account:" prefix, while the provider rules
            # name them by id. The membership check in the preflight has already
            # accepted exactly one of the two spellings.
            provider_ids = _configured_provider_ids(container)
            if provider_ids is not None and provider not in provider_ids:
                stripped = provider.removeprefix("account:")
                if stripped in provider_ids:
                    provider = stripped
            selected["providerId"] = provider
        if targets.get("model"):
            selected["modelId"] = targets["model"]
        if targets.get("effort"):
            options = selected.setdefault("options", {})
            if not isinstance(options, dict):
                raise ValueError(
                    "ZCode selection expects defaultModelSelection.options to be an object"
                )
            options["reasoningLevel"] = targets["effort"]
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)


def zcode_run_env(env: dict[str, str], backend: dict[str, Any], run_dir: Path) -> dict[str, str]:
    """Copy only provider/login material from a managed seed, never its sessions.

    OS-keychain credentials are path-bound. Operators log into the seed with a
    managed credential-secret file; no vendor cryptography is reimplemented.
    Missing/expired credentials are classified by the ordinary auth detector.

    The credential namespace is STAGED beside .zcode/v2 and committed only
    after every fallible step (copy, selection write, cli config) succeeded:
    a refused or interrupted preparation removes exactly the mutations it
    made and leaves an older retained namespace, the native session store
    and the home marker byte-identical.
    """
    inputs = _managed_inputs(env, backend)
    if inputs["bootstrap_problem"]:
        raise ValueError(inputs["bootstrap_problem"])
    seed_dir = inputs["seed_dir"]
    home = run_dir.resolve() / ZCODE_HOME_NAME
    created_home = False
    if home.exists():
        marker = home / ".ai-task-owned"
        if home.is_symlink() or marker.is_symlink() or not marker.is_file() or marker.read_text() != "zcode-run-home-v1":
            raise ValueError("refusing unowned ZCode home")
    else:
        home.mkdir(mode=0o700)
        (home / ".ai-task-owned").write_text("zcode-run-home-v1", encoding="utf-8")
        created_home = True
    namespace = home / ".zcode"
    target = namespace / "v2"
    staging = namespace / "v2.prepare"
    retired = namespace / "v2.retired"
    runtime = namespace / "cli"
    cli_temp = namespace / "cli-config.prepare"
    if any(path.is_symlink() for path in (
        namespace, target, staging, retired, runtime,
        runtime / "config.json", cli_temp,
    )):
        raise ValueError("refusing symlinked ZCode credential namespace")
    created_namespace = not namespace.exists()
    created_runtime = False
    committed = False
    # Own leftovers from an interrupted earlier preparation of this same run:
    # stale staging is dropped, an interrupted commit restores the retained
    # original when the swap never finished (or drops the superseded backup).
    # Anything else at these names is foreign — refuse before any mutation.
    if staging.is_dir():
        shutil.rmtree(staging)
    elif staging.exists():
        raise ValueError("unexpected ZCode credential staging artifact")
    if retired.is_dir():
        if target.exists():
            shutil.rmtree(retired)
        else:
            os.rename(retired, target)
    elif retired.exists():
        raise ValueError("unexpected ZCode credential staging artifact")
    try:
        staging.mkdir(mode=0o700, parents=True)
        for name in ZCODE_SEED_FILES:
            source = seed_dir / name
            if source.is_file():
                destination = staging / name
                # A fresh inode: no symlink/hardlink can share mutable login state.
                with destination.open("xb") as stream:
                    os.chmod(destination, 0o600)
                    stream.write(source.read_bytes())
        # the per-invocation selection mutates only this run's
        # copy, never the shared seed. The vendor CLI reads it from here.
        binding = backend.get("zcode_binding_selection")
        requested = backend.get("zcode_selection")
        if isinstance(binding, dict) and binding:
            # the full launch binding wins, so a resumed session
            # cannot pick up drifted seed values for bound fields.
            _apply_zcode_selection(staging, binding)
        elif isinstance(requested, dict) and requested:
            _apply_zcode_selection(staging, requested)
        created_runtime = not runtime.exists()
        runtime.mkdir(mode=0o700, exist_ok=True)
        # Atomic replace: a failed write never corrupts a retained config.
        cli_temp.write_text(json.dumps({
            "features": {"mcp": False, "subagent": False, "memory": False, "skill": False},
            "memory": {"use": False}, "plugins": {"enabled": False},
            "skills": {"enabled": False}, "hooks": {"enabled": False},
        }), encoding="utf-8")
        os.replace(cli_temp, runtime / "config.json")
        # Commit: everything fallible is done — retire the old namespace,
        # move the staged copy in, then drop the backup. The namespace is
        # run-owned seed material plus the selection write; a prior attempt
        # or interrupted preparation left it behind, and the bound selection
        # it carried is durable on the run record.
        if target.exists():
            os.rename(target, retired)
        os.rename(staging, target)
        committed = True
        if retired.exists():
            shutil.rmtree(retired)
    except BaseException:
        # Compensate ONLY this call's mutations: restore the retained
        # original the commit displaced, drop the staged copy and any
        # directories this preparation itself created — never an unrelated
        # retained namespace, session store or home.
        try:
            if target.is_dir() and (committed or retired.exists()):
                shutil.rmtree(target)
            if retired.exists():
                os.rename(retired, target)
            if staging.exists():
                shutil.rmtree(staging) if staging.is_dir() else staging.unlink()
            cli_temp.unlink(missing_ok=True)
            if created_runtime:
                shutil.rmtree(runtime, ignore_errors=True)
            if created_namespace:
                shutil.rmtree(namespace, ignore_errors=True)
            if created_home:
                shutil.rmtree(home, ignore_errors=True)
        except OSError:
            pass
        raise
    # Storage, personal config, logs and session overrides must not point back
    # to the caller. Preserve only supported transport settings — the same
    # pure projection admission consumed.
    isolated = dict(inputs["env"])
    isolated.update(HOME=str(home), USERPROFILE=str(home), ZCODE_DATA_BASE_DIR=str(home),
                    ZCODE_STORAGE_DIR=str(namespace),
                    ZCODE_SESSION_DB_PATH=str(namespace / "cli/db/db.sqlite"))
    if (target / "credential-secret").is_file():
        isolated["ZCODE_CREDENTIAL_SECRET_FILE"] = str(target / "credential-secret")
    return isolated


def cleanup_zcode_home(root: Path, run: dict[str, Any]) -> None:
    """Remove run-local authentication, retaining native context for explicit resume."""
    run_id = str(run.get("id", ""))
    expected = root.resolve() / ".ai-task" / "runs" / run_id
    if not run_id or Path(run_id).name != run_id:
        return
    directory = root / str(run.get("run_dir", ""))
    if directory.is_symlink() or directory.resolve() != expected:
        return
    home = directory / ZCODE_HOME_NAME
    if home.is_symlink():
        return
    marker = home / ".ai-task-owned"
    try:
        if marker.is_file() and not marker.is_symlink() and marker.read_text(encoding="utf-8") == "zcode-run-home-v1":
            namespace = home / ".zcode"
            credentials = namespace / "v2"
            if namespace.is_symlink() or credentials.is_symlink():
                run["credentials_cleanup"] = "refused: symlinked credential namespace"
                return
            if credentials.exists():
                shutil.rmtree(credentials)
            run["credentials_cleanup"] = "removed"
            run["session_home_retained"] = True
    except FileNotFoundError:
        pass  # Another finalizer already removed this run's private scratch.


def capture_json_response(root: Path, run: dict[str, Any], key: str) -> None:
    """Keep the raw JSON log and expose the final response as Markdown."""
    try:
        raw = (root / str(run["stdout"])).read_text(encoding="utf-8")
        payload = json.loads(raw)
        response = payload.get(key) if isinstance(payload, dict) else None
    except (OSError, ValueError, KeyError) as exc:
        run["status"] = "failed"
        run["status_note"] = f"invalid backend JSON response: {exc}"
        return
    if not isinstance(response, str):
        run["status"] = "failed"
        run["status_note"] = f"invalid backend JSON response: missing string {key}"
        return
    final = root / str(run["run_dir"]) / "final.md"
    final.write_text(response, encoding="utf-8")
    run["final_message"] = str(final.relative_to(root))
