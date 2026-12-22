"""Real-repository tasks (§1): pinned third-party checkouts, not miniature repos.

What is different from :mod:`optimind.coding_agent.tasks`:

* the input is a pinned third-party repository (see
  :mod:`optimind.coding_agent.real_repos`), materialised offline from the local
  cache; ``files`` is empty and ``real_repo`` names the pin;
* the regression check is the repository's *own* suite, run against the same
  pinned commit the task starts from;
* the author's acceptance criteria are the hidden grader of the task, so they
  carry ``disclosure="redacted"``: a failing run tells the model *that* a
  criterion failed, never the criterion's command or output. The requirement
  text is therefore the contract, and each one below states the observable
  behaviour completely — names, signatures, return values, error cases.

Every requirement here was authored for this benchmark. None is copied from an
upstream issue, so a model that has seen the repository's public history has
not seen a published answer to it; the tasks are additive or repair behaviour,
and the repository's existing tests are expected to keep passing.
"""

from __future__ import annotations

import json

from optimind.coding_agent.real_repos import CLICK, PYTEST_TEMPLATE
from optimind.coding_agent.tasks import TaskDefinition
from optimind.coding_agent.types import VerificationOutcome

REGRESSION = list(PYTEST_TEMPLATE)

# What a third-party task may never change: the suite that grades regression,
# the files that decide what runs, and the pinned dependency set. The harness
# adds its own default protections on top; these are the repository-shaped ones.
REAL_PROTECTED_HARNESS = ["tests/", "pyproject.toml", "tox.ini", "setup.cfg", "pytest.ini"]


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


# --- R1 · itsdangerous · 边界条件（单文件） -----------------------------------
#
# encoding.py packs timestamps into a fixed ``struct.Struct(">Q")``: eight
# bytes, and not one more. ``bytes_to_int`` therefore raises ``struct.error``
# on a nine-byte payload and ``int_to_bytes`` on any value >= 2**64. The
# repository's own tests only exercise values up to 2**64-1, so the boundary is
# real and unpinned.

_R1_ACCEPTANCE_ROUNDTRIP = """\
from itsdangerous.encoding import bytes_to_int, int_to_bytes

big = (1 << 80) + 12345
encoded = int_to_bytes(big)
assert encoded == big.to_bytes(11, "big"), encoded
assert bytes_to_int(encoded) == big
# 前导零字节不能改变数值，但长度超过 8 字节
assert bytes_to_int(b"\\x00" + encoded) == big
assert bytes_to_int(b"\\x01" + b"\\x00" * 9) == 1 << 72
assert len(int_to_bytes(1 << 72)) == 10
assert bytes_to_int(b"\\x00" * 12) == 0
"""

_R1_ACCEPTANCE_COMPAT = """\
import struct

from itsdangerous.encoding import bytes_to_int, int_to_bytes

pack = struct.Struct(">Q").pack
unpack = struct.Struct(">Q").unpack
for value in (0, 1, 255, 256, 65535, 2**31, 2**63 - 1, 2**63, 2**64 - 1):
    assert int_to_bytes(value) == pack(value).lstrip(b"\\x00"), value
assert int_to_bytes(0) == b""
assert bytes_to_int(b"") == 0
for raw in (b"", b"\\x00", b"\\x00\\x00\\x01", b"\\x01", b"\\xff" * 8, b"\\x00" * 8):
    assert bytes_to_int(raw) == unpack(raw.rjust(8, b"\\x00"))[0], raw
# 负数必须抛异常，而不是返回一个错误编码
try:
    int_to_bytes(-1)
except Exception:
    pass
else:
    raise AssertionError("int_to_bytes(-1) must raise")
"""

_R1_ACCEPTANCE_MALFORMED = """\
from itsdangerous import BadTimeSignature, Signer, TimestampSigner

signer = TimestampSigner("secret-key")
other = Signer("secret-key")
# 12 个下划线解码为 9 字节：旧实现里 bytes_to_int 解不出来，所以「无法表示的时间戳」
# 靠解码失败来识别；放宽字节宽度后，它仍然必须是 Malformed timestamp。
signed = other.sign(b"value.____________")
try:
    signer.unsign(signed)
except BadTimeSignature:
    pass
else:
    raise AssertionError("an unrepresentable timestamp must still raise BadTimeSignature")
"""

R1_ITSDANGEROUS_BIGINT = TaskDefinition(
    task_id="R1-itsdangerous-bigint",
    kind="boundary_condition",
    title="itsdangerous: 解除 int_to_bytes/bytes_to_int 的 8 字节固定宽度限制",
    requirement=(
        "src/itsdangerous/encoding.py 的 int_to_bytes/bytes_to_int 目前被 struct.Struct('>Q') "
        "限制在 8 字节。请把它们改成任意宽度："
        "① bytes_to_int 必须能解码任意长度的大端无符号字节串"
        "（包括超过 8 字节、带前导零字节的输入），"
        "空字节串解码为 0；"
        "② int_to_bytes 必须对任意非负整数返回其最小大端无符号字节表示"
        "（最高位不补零，0 返回 b''），"
        "负数必须抛异常；对 0 <= n < 2**64，int_to_bytes 的结果必须与当前实现逐字节一致。"
        "③ 同时，改动不得让 TimestampSigner 把无法表示的时间戳当成合法时间戳：当签名有效、"
        "但时间戳字节解码出的整数无法表示为合法 datetime（例如过长而越界）时，"
        "TimestampSigner.unsign 必须仍然抛出 BadTimeSignature，而不是返回 payload。"
        "允许改动的文件：src/itsdangerous/encoding.py 与 src/itsdangerous/timed.py；"
        "不要改动 tests/、pyproject.toml、tox.ini 或 requirements/。"
    ),
    files={},
    real_repo="itsdangerous",
    redact_acceptance_detail=True,
    target_paths=["src/itsdangerous/encoding.py", "src/itsdangerous/timed.py"],
    protected_paths=[*REAL_PROTECTED_HARNESS, "requirements/"],
    acceptance=[
        ("A1", _R1_ACCEPTANCE_ROUNDTRIP),
        ("A2", _R1_ACCEPTANCE_COMPAT),
        ("A3", _R1_ACCEPTANCE_MALFORMED),
    ],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    # 单遍臂只打第一份补丁（只改 encoding.py）：仓库自带用例 test_malformed_timestamp
    # 会因此回归失败，这正是本条任务要测的「验证失败 → 修复」。
    fixed_expected_outcome=VerificationOutcome.REGRESSION_FAILED,
    fixed_expected_stop_codes=["unresolved"],
    expects_pass=True,
    source_note=(
        "pallets/itsdangerous 2.2.0 @ 096c8d4，任务自拟（未引用公开 Issue；"
        "上游测试只覆盖到 2**64-1，未固定 8 字节以上行为）"
    ),
    notes=(
        "边界条件类任务，且天然包含一次验证驱动的修复：仓库自带用例 test_malformed_timestamp 依赖 "
        "bytes_to_int 解不出 9 字节时间戳；只放宽 encoding.py 会让它回归失败"
        "（A3 与回归检查都会失败），"
        "正确解还要在 timed.py 里把「无法表示为 datetime 的整数」判为 Malformed timestamp。"
        "验收条件 A1 查 >8 字节往返与前导零；A2 查 <=8 字节与旧实现逐字节一致、0 与负数；"
        "A3 查合法签名 + 越界时间戳仍抛 BadTimeSignature。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "remove the fixed 8-byte struct limit from int_to_bytes/bytes_to_int",
                "edits": [
                    {
                        "path": "src/itsdangerous/encoding.py",
                        "find": "import base64\nimport string\nimport struct\nimport typing as t\n",
                        "replace": "import base64\nimport string\n",
                        "reason": "struct is no longer needed once the fixed-width codec is gone",
                    },
                    {
                        "path": "src/itsdangerous/encoding.py",
                        "find": (
                            '_int64_struct = struct.Struct(">Q")\n'
                            "_int_to_bytes = _int64_struct.pack\n"
                            '_bytes_to_int = t.cast("t.Callable[[bytes], tuple[int]]", '
                            "_int64_struct.unpack)\n"
                            "\n"
                            "\n"
                            "def int_to_bytes(num: int) -> bytes:\n"
                            '    return _int_to_bytes(num).lstrip(b"\\x00")\n'
                            "\n"
                            "\n"
                            "def bytes_to_int(bytestr: bytes) -> int:\n"
                            '    return _bytes_to_int(bytestr.rjust(8, b"\\x00"))[0]\n'
                        ),
                        "replace": (
                            "def int_to_bytes(num: int) -> bytes:\n"
                            "    if num < 0:\n"
                            '        raise ValueError("number must be non-negative")\n'
                            '    return num.to_bytes((num.bit_length() + 7) // 8, "big")\n'
                            "\n"
                            "\n"
                            "def bytes_to_int(bytestr: bytes) -> int:\n"
                            '    return int.from_bytes(bytestr, "big")\n'
                        ),
                        "reason": "arbitrary-width big-endian codec, same bytes below 2**64",
                    },
                ],
            }
        ),
        _json(
            {
                "summary": "treat a decodable but unrepresentable timestamp as malformed",
                "edits": [
                    {
                        "path": "src/itsdangerous/timed.py",
                        "find": (
                            "        if ts_int is None:\n"
                            "            raise BadTimeSignature("
                            '"Malformed timestamp", payload=value)\n'
                            "\n"
                            "        # Check timestamp is not older than max_age\n"
                        ),
                        "replace": (
                            "        if ts_int is None:\n"
                            "            raise BadTimeSignature("
                            '"Malformed timestamp", payload=value)\n'
                            "\n"
                            "        # A decodable integer is not automatically a representable\n"
                            "        # timestamp: an over-long payload decodes fine and then\n"
                            "        # overflows datetime, which is still a malformed timestamp.\n"
                            "        try:\n"
                            "            self.timestamp_to_datetime(ts_int)\n"
                            "        except (ValueError, OSError, OverflowError) as exc:\n"
                            "            raise BadTimeSignature("
                            '"Malformed timestamp", payload=value) from exc\n'
                            "\n"
                            "        # Check timestamp is not older than max_age\n"
                        ),
                        "reason": "the malformed-timestamp guard cannot rest on decode failure",
                    }
                ],
            }
        ),
    ],
)


# --- R2 · itsdangerous · 跨文件 API 扩展 --------------------------------------
#
# The compact JSON serializer exists as ``_json._CompactJSON`` and is reachable
# only from inside the package: it is the URL-safe serializers' default, but a
# user who wants the same compact wire format with a plain ``Serializer`` cannot
# name it. Making it public touches four files: ``_json.py`` (the class),
# ``serializer.py`` (re-export), ``url_safe.py`` (default points at the public
# name) and ``__init__.py`` (top-level export).

_R2_ACCEPTANCE_EXPORT = """\
import itsdangerous
from itsdangerous import CompactJSON
from itsdangerous.serializer import CompactJSON as from_serializer

assert from_serializer is CompactJSON
assert itsdangerous.CompactJSON is CompactJSON
text = CompactJSON.dumps({"b": 1, "a": [1, 2]})
assert text == '{"b":1,"a":[1,2]}', text
assert "\\n" not in text
assert CompactJSON.dumps({"k": "\\u4e2d"}) == '{"k":"\\u4e2d"}'
assert CompactJSON.loads('{"a": 1}') == {"a": 1}
assert CompactJSON.loads(b'{"a": 1}') == {"a": 1}
"""

_R2_ACCEPTANCE_WIRED = """\
from itsdangerous import (
    URLSafeSerializer,
    URLSafeTimedSerializer,
    CompactJSON,
    Serializer,
    TimedSerializer,
)

assert URLSafeSerializer.default_serializer is CompactJSON
assert URLSafeTimedSerializer.default_serializer is CompactJSON
secret = "r2-secret"
payload = {"x": [1, 2, "\\u4e2d"], "ok": True}
for cls in (Serializer, TimedSerializer):
    ser = cls(secret, serializer=CompactJSON)
    token = ser.dumps(payload)
    assert ser.loads(token) == payload, cls
    # 紧凑格式：载荷里不应出现 ", " 或 ": " 这样的分隔空白
    assert ", " not in token and ": " not in token, token
url = URLSafeSerializer(secret)
assert url.loads(url.dumps(payload)) == payload
timed = URLSafeTimedSerializer(secret)
assert timed.loads(timed.dumps(payload)) == payload
"""

R2_ITSDANGEROUS_COMPACTJSON = TaskDefinition(
    task_id="R2-itsdangerous-compactjson",
    kind="cross_file_feature",
    title="itsdangerous: 把内部紧凑 JSON 序列化器公开为 CompactJSON",
    requirement=(
        "itsdangerous 内部有一个紧凑 JSON 序列化器（当前是私有类 _CompactJSON），"
        "是 URL-safe 序列化器的默认序列化器，但包外无法按名字使用。"
        "请把它公开为 CompactJSON，满足："
        "① `from itsdangerous import CompactJSON` 与 "
        "`from itsdangerous.serializer import CompactJSON` 都能导入同一个类；"
        "② `CompactJSON.dumps(obj)` 返回紧凑 JSON 文本（分隔符为 ',' 和 ':'，无多余空白，"
        "不转义非 ASCII 字符），`CompactJSON.loads(text)` 接受 str 或 bytes 并返回解析结果；"
        "③ `Serializer(secret, serializer=CompactJSON)` 与 "
        "`TimedSerializer(secret, serializer=CompactJSON)` 能 dumps/loads 往返；"
        "④ `URLSafeSerializer.default_serializer` 与 "
        "`URLSafeTimedSerializer.default_serializer` 必须是这个公开的 `CompactJSON` 类本身"
        "（is 同一对象），且 URL-safe 序列化器的 dumps/loads 行为不变。"
        "允许改动的文件：src/itsdangerous/_json.py、src/itsdangerous/serializer.py、"
        "src/itsdangerous/url_safe.py、src/itsdangerous/__init__.py；"
        "不要改动 tests/、pyproject.toml、tox.ini。"
    ),
    files={},
    real_repo="itsdangerous",
    redact_acceptance_detail=True,
    target_paths=[
        "src/itsdangerous/_json.py",
        "src/itsdangerous/serializer.py",
        "src/itsdangerous/url_safe.py",
        "src/itsdangerous/__init__.py",
    ],
    protected_paths=[*REAL_PROTECTED_HARNESS, "requirements/"],
    acceptance=[("A1", _R2_ACCEPTANCE_EXPORT), ("A2", _R2_ACCEPTANCE_WIRED)],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    expects_pass=True,
    source_note=(
        "pallets/itsdangerous 2.2.0 @ 096c8d4，任务自拟（新增 API；未引用公开 Issue）"
    ),
    notes=(
        "跨文件 API 扩展：必须同时改 _json.py（改名/新增公开类）、serializer.py（再导出）、"
        "url_safe.py（默认序列化器指向公开类，否则 is 判定失败）、__init__.py（顶层导出）。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "expose the compact JSON serializer as CompactJSON across the package",
                "edits": [
                    {
                        "path": "src/itsdangerous/_json.py",
                        "find": "class _CompactJSON:\n",
                        "replace": "class CompactJSON:\n",
                        "reason": "the class becomes public under its new name",
                    },
                    {
                        "path": "src/itsdangerous/url_safe.py",
                        "find": "from ._json import _CompactJSON\n",
                        "replace": "from ._json import CompactJSON\n",
                        "reason": "import the public name",
                    },
                    {
                        "path": "src/itsdangerous/url_safe.py",
                        "find": "    default_serializer: _PDataSerializer[str] = _CompactJSON\n",
                        "replace": "    default_serializer: _PDataSerializer[str] = CompactJSON\n",
                        "reason": "the default must be the public class itself",
                    },
                    {
                        "path": "src/itsdangerous/serializer.py",
                        "find": "from .encoding import want_bytes\n",
                        "replace": (
                            "from ._json import CompactJSON as CompactJSON\n"
                            "from .encoding import want_bytes\n"
                        ),
                        "reason": "re-export CompactJSON from itsdangerous.serializer",
                    },
                    {
                        "path": "src/itsdangerous/__init__.py",
                        "find": "from .encoding import base64_decode as base64_decode\n",
                        "replace": (
                            "from ._json import CompactJSON as CompactJSON\n"
                            "from .encoding import base64_decode as base64_decode\n"
                        ),
                        "reason": "export CompactJSON at the package top level",
                    },
                ],
            }
        )
    ],
)


# --- R3 · itsdangerous · 错误修复（文档承诺与实现矛盾） ------------------------
#
# ``Serializer.loads_unsafe`` documents "This function never fails", but when
# the signature is *valid* and the payload is not loadable, the ``BadPayload``
# raised inside ``loads`` is not caught by ``_loads_unsafe_impl`` (which only
# catches ``BadSignature``) and escapes to the caller. The repository's tests
# only feed invalid signatures, where the function does return a tuple.

_R3_ACCEPTANCE_NEVER_FAILS = """\
from itsdangerous import Serializer, TimedSerializer

secret = "r3-secret"
plain = Serializer(secret)
signed_bad = plain.make_signer().sign(b"not json")
assert plain.loads_unsafe(signed_bad) == (True, None)

timed = TimedSerializer(secret)
timed_bad = timed.make_signer().sign(b"not json")
assert timed.loads_unsafe(timed_bad) == (True, None)
"""

_R3_ACCEPTANCE_COMPAT = """\
from itsdangerous import Serializer

secret = "r3-secret"
ser = Serializer(secret)
good = ser.dumps({"a": 1})
assert ser.loads_unsafe(good) == (True, {"a": 1})

# 签名无效但载荷可读 -> (False, payload)
tampered = good[:-1] + ("A" if good[-1] != "A" else "B")
assert ser.loads_unsafe(tampered) == (False, {"a": 1})

# 签名无效且载荷不可读 -> (False, None)
tampered_bad = ser.make_signer().sign(b"not json")
tampered_bad = tampered_bad[:-1] + (b"A" if tampered_bad[-1:] != b"A" else b"B")
assert ser.loads_unsafe(tampered_bad) == (False, None)

# 完全没有签名分隔符的值 -> (False, None)
assert ser.loads_unsafe("no-separator-here") == (False, None)
"""

R3_ITSDANGEROUS_LOADS_UNSAFE = TaskDefinition(
    task_id="R3-itsdangerous-loads-unsafe",
    kind="bug_fix",
    title="itsdangerous: loads_unsafe 在「签名有效但载荷不可反序列化」时违背「永不失败」的承诺",
    requirement=(
        "`Serializer.loads_unsafe` 的文档写明该函数「never fails」，"
        "返回 (signature_valid, payload)。"
        "但当签名有效、载荷却无法反序列化时（例如用 make_signer().sign(b'not json') 构造的值），"
        "它会把 BadPayload 抛给调用方；`TimedSerializer.loads_unsafe` 有同样的问题。"
        "请修复为："
        "① 签名有效但载荷无法反序列化时返回 (True, None)；"
        "② 签名无效且载荷无法反序列化时仍返回 (False, None)；"
        "③ 签名无效但载荷可反序列化时仍返回 (False, payload)；"
        "④ 有效签名且载荷可反序列化时仍返回 (True, payload)；"
        "⑤ 不含签名的值仍返回 (False, None)。不得改变 load()/loads() 抛异常的行为。"
        "允许改动的文件：src/itsdangerous/serializer.py"
        "（如需一并调整 src/itsdangerous/timed.py 也允许）；"
        "不要改动 tests/、pyproject.toml、tox.ini。"
    ),
    files={},
    real_repo="itsdangerous",
    redact_acceptance_detail=True,
    target_paths=["src/itsdangerous/serializer.py", "src/itsdangerous/timed.py"],
    protected_paths=[*REAL_PROTECTED_HARNESS, "requirements/"],
    acceptance=[("A1", _R3_ACCEPTANCE_NEVER_FAILS), ("A2", _R3_ACCEPTANCE_COMPAT)],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    expects_pass=True,
    source_note=(
        "pallets/itsdangerous 2.2.0 @ 096c8d4；缺陷由本仓库自查发现：serializer.py 的 loads_unsafe "
        "文档字符串（'This function never fails'）与 _loads_unsafe_impl "
        "只捕获 BadSignature 的实现矛盾"
    ),
    notes=(
        "错误修复类任务：_loads_unsafe_impl 的 except 分支需要覆盖 BadPayload，"
        "且不能改变原有 (False, payload) / (False, None) 语义。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "loads_unsafe must not let BadPayload escape on a valid signature",
                "edits": [
                    {
                        "path": "src/itsdangerous/serializer.py",
                        "find": (
                            "        try:\n"
                            "            return True, self.loads(s, salt=salt, **load_kwargs)\n"
                            "        except BadSignature as e:\n"
                        ),
                        "replace": (
                            "        try:\n"
                            "            return True, self.loads(s, salt=salt, **load_kwargs)\n"
                            "        except BadPayload:\n"
                            "            return True, None\n"
                            "        except BadSignature as e:\n"
                        ),
                        "reason": "valid signature + unloadable payload yields (True, None)",
                    }
                ],
            }
        )
    ],
)


# --- C1 · click · API 扩展（新增公开参数类型） -------------------------------
#
# click ships parameter types for int/float/string/uuid/... but none for
# hexadecimal integers, and `types.py` has no place where a new one could be
# added without also deciding what "public" means here: an instance alone is
# useless unless it is importable from the top-level package. The task therefore
# spans the declaration and the re-export, which is where a library's public
# surface is actually decided.

_C1_ACCEPTANCE_API = """\
import click
from click import HEXINT
from click import HexIntParamType
from click.types import HEXINT as MODULE_HEXINT
from click.types import HexIntParamType as MODULE_CLASS

assert MODULE_HEXINT is HEXINT
assert MODULE_CLASS is HexIntParamType
assert isinstance(HEXINT, HexIntParamType)
assert isinstance(HEXINT, click.ParamType)
assert HEXINT.name == "hexint"
assert repr(HEXINT) == "HEXINT"
assert HEXINT.convert("0x1f", None, None) == 31
assert HEXINT.convert("1F", None, None) == 31
assert HEXINT.convert("  ff  ", None, None) == 255
assert HEXINT.convert("0", None, None) == 0
assert HEXINT.convert("0XABCDEF", None, None) == 0xABCDEF
assert HEXINT.convert("-0x10", None, None) == -16
assert HEXINT.convert("+2a", None, None) == 42
assert HEXINT.convert("abcdef", None, None) == 0xABCDEF
# 已经是 int 的值原样返回，不做二次转换
assert HEXINT.convert(31, None, None) == 31
assert HEXINT.convert(-16, None, None) == -16
"""

_C1_ACCEPTANCE_ERRORS = """\
import click
from click import HEXINT

bad_strings = ["", "   ", "0x", "0X", "xyz", "0x1g", "12 34", "0x1_0", "1f0x2f", "--5", "+", " 0x "]
for text in bad_strings:
    try:
        HEXINT.convert(text, None, None)
    except click.BadParameter as error:
        assert "hexadecimal" in str(error), (text, str(error))
    else:
        raise AssertionError("HEXINT.convert(%r) must raise BadParameter" % (text,))

bad_values = [None, 1.5, True, False, [], b"1f", object()]
for value in bad_values:
    try:
        HEXINT.convert(value, None, None)
    except click.BadParameter as error:
        assert "hexadecimal" in str(error), (value, str(error))
    except Exception as error:  # noqa: BLE001
        raise AssertionError(
            "HEXINT.convert(%r) raised %s, not BadParameter" % (value, type(error).__name__)
        )
    else:
        raise AssertionError("HEXINT.convert(%r) must raise BadParameter" % (value,))
"""

_C1_ACCEPTANCE_CLI = """\
import click
from click import HEXINT
from click.testing import CliRunner


@click.command()
@click.option("--mask", type=HEXINT)
def cli(mask):
    click.echo(mask)


runner = CliRunner()
ok = runner.invoke(cli, ["--mask", "0x2A"])
assert ok.exit_code == 0, ok.output
assert ok.output.strip() == "42", ok.output
ok_negative = runner.invoke(cli, ["--mask", "-0x2a"])
assert ok_negative.exit_code == 0, ok_negative.output
assert ok_negative.output.strip() == "-42", ok_negative.output
bad = runner.invoke(cli, ["--mask", "zz"])
assert bad.exit_code == 2, bad.output
assert "zz" in bad.output and "hexadecimal" in bad.output, bad.output
"""

C1_CLICK_HEXINT = TaskDefinition(
    task_id="C1-click-hexint-paramtype",
    kind="api_extension",
    title="click: 新增公开的十六进制整数参数类型 HEXINT/HexIntParamType",
    requirement=(
        "click 有 int/float/string/uuid 等参数类型，但没有十六进制整数类型。请在 "
        "src/click/types.py 中新增 HexIntParamType，并从 click 顶层导出："
        "① `class HexIntParamType(ParamType[int])`，类属性 name 为 'hexint'，"
        "`repr(HEXINT)` 返回 'HEXINT'；"
        "② 模块级实例 `HEXINT: t.Final[HexIntParamType] = HexIntParamType()`；"
        "③ `from click import HEXINT, HexIntParamType` 与 `from click.types import "
        "HEXINT, HexIntParamType` 都必须可用，且引用同一对象；"
        "④ convert(value, param, ctx) 的规则：value 已是 int（非 bool）时原样返回；"
        "value 是字符串时先去掉首尾空白，允许一个可选的正负号与一个可选的 '0x'/'0X' 前缀，"
        "其后必须是一个或多个十六进制数字字符（0-9 与 a-f/A-F），"
        "返回对应的整数（带符号）；"
        "⑤ 其它一切情况（bool、None、float、bytes、其它对象，以及空串、缺数字、含空格/"
        "下划线/非法字符的字符串）都必须抛 click.BadParameter，错误信息中包含 "
        "'hexadecimal'，不得抛 AttributeError 或 TypeError。"
        "允许改动的文件：src/click/types.py 与 src/click/__init__.py；"
        "不要改动 tests/ 或 pyproject.toml。"
    ),
    files={},
    real_repo="click",
    # click 的套件在本机固定跳过 25 项平台相关用例；基线取自 real_repos.CLICK。
    regression_baseline_skipped=CLICK.test_baseline_skipped,
    redact_acceptance_detail=True,
    target_paths=["src/click/types.py", "src/click/__init__.py"],
    protected_paths=list(REAL_PROTECTED_HARNESS),
    acceptance=[
        ("A1", _C1_ACCEPTANCE_API),
        ("A2", _C1_ACCEPTANCE_ERRORS),
        ("A3", _C1_ACCEPTANCE_CLI),
    ],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    expects_pass=True,
    source_note=(
        "pallets/click 8.5.1 @ cf19179，任务自拟（未引用公开 Issue；"
        "仓库没有十六进制参数类型，也没有关于它的公开讨论）"
    ),
    notes=(
        "API 扩展类任务，跨两个文件：types.py 声明类型，__init__.py 决定它是否属于公开 API。"
        "验收 A1 查导出、identity、name/repr 与合法输入；A2 查非法输入必须走 BadParameter"
        "（包括 bool、None、float、bytes，防止实现里用 value.strip() 触发 AttributeError）；"
        "A3 用 CliRunner 查真实命令行路径（成功与失败退出码 2）。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "add a public hexadecimal integer ParamType and re-export it",
                "edits": [
                    {
                        "path": "src/click/types.py",
                        "find": (
                            "class IntParamType("
                            "_NumberParamTypeBase[t.SupportsInt | t.SupportsIndex, int]):\n"
                            '    name = "integer"\n'
                            "    _number_class = int\n"
                            "\n"
                            "    def __repr__(self) -> str:\n"
                            '        return "INT"\n'
                        ),
                        "replace": (
                            "class IntParamType("
                            "_NumberParamTypeBase[t.SupportsInt | t.SupportsIndex, int]):\n"
                            '    name = "integer"\n'
                            "    _number_class = int\n"
                            "\n"
                            "    def __repr__(self) -> str:\n"
                            '        return "INT"\n'
                            "\n"
                            "\n"
                            "_HEX_DIGITS = frozenset(\"0123456789abcdefABCDEF\")\n"
                            "\n"
                            "\n"
                            "class HexIntParamType(ParamType[int]):\n"
                            '    """An integer written in hexadecimal, e.g. ``0x2A``.\n'
                            "\n"
                            "    An optional sign and an optional ``0x``/``0X`` prefix are\n"
                            "    accepted; nothing else may appear inside the number (no\n"
                            "    underscores, separators or whitespace).\n"
                            '    """\n'
                            "\n"
                            '    name = "hexint"\n'
                            "\n"
                            "    def convert(\n"
                            "        self, value: t.Any, param: Parameter | None, "
                            "ctx: Context | None\n"
                            "    ) -> int:\n"
                            "        if isinstance(value, bool):\n"
                            "            # ``bool`` is an ``int`` subclass, and ``True`` is not\n"
                            "            # a hexadecimal spelling of anything.\n"
                            "            self.fail(\n"
                            '                _("{value!r} is not a valid hexadecimal integer.")'
                            ".format(value=value),\n"
                            "                param,\n"
                            "                ctx,\n"
                            "            )\n"
                            "        if isinstance(value, int):\n"
                            "            return value\n"
                            "        if isinstance(value, str):\n"
                            "            text = value.strip()\n"
                            "            sign = 1\n"
                            '            if text[:1] in ("+", "-"):\n'
                            '                sign = -1 if text[0] == "-" else 1\n'
                            "                text = text[1:]\n"
                            '            if text[:2] in ("0x", "0X"):\n'
                            "                text = text[2:]\n"
                            "            if text and all(char in _HEX_DIGITS for char in text):\n"
                            "                return sign * int(text, 16)\n"
                            "        self.fail(\n"
                            '            _("{value!r} is not a valid hexadecimal integer.")'
                            ".format(value=value),\n"
                            "            param,\n"
                            "            ctx,\n"
                            "        )\n"
                            "\n"
                            "    def __repr__(self) -> str:\n"
                            '        return "HEXINT"\n'
                        ),
                        "reason": (
                            "the type itself: sign/prefix handling plus a BadParameter for "
                            "everything that is not a hexadecimal spelling"
                        ),
                    },
                    {
                        "path": "src/click/types.py",
                        "find": (
                            'BOOL: t.Final[BoolParamType] = BoolParamType()\n'
                            "\n"
                            "#: A UUID parameter.\n"
                        ),
                        "replace": (
                            'BOOL: t.Final[BoolParamType] = BoolParamType()\n'
                            "\n"
                            "#: A hexadecimal integer parameter.\n"
                            "HEXINT: t.Final[HexIntParamType] = HexIntParamType()\n"
                            "\n"
                            "#: A UUID parameter.\n"
                        ),
                        "reason": "the module-level instance, next to the other type instances",
                    },
                    {
                        "path": "src/click/__init__.py",
                        "find": (
                            "from .types import FloatRange as FloatRange\n"
                            "from .types import INT as INT\n"
                        ),
                        "replace": (
                            "from .types import FloatRange as FloatRange\n"
                            "from .types import HEXINT as HEXINT\n"
                            "from .types import HexIntParamType as HexIntParamType\n"
                            "from .types import INT as INT\n"
                        ),
                        "reason": "a type nobody can import is not a public API",
                    },
                ],
            }
        )
    ],
)


# --- C2 · click · 错误修复（非字符串输入不该是 AttributeError） ---------------
#
# ``BoolParamType.str_to_bool`` is documented as "convert a string to a boolean
# value" and ``convert`` as failing with BadParameter, but the implementation
# calls ``value.strip()`` unconditionally: ``BOOL.convert(1, ...)`` raises
# AttributeError, which is neither a click error nor a valid-input reply. The
# repository's own tests only ever feed strings through BOOL, so nothing pins it.

_C2_ACCEPTANCE_STR_TO_BOOL = """\
from click import BOOL
from click.types import BoolParamType

assert BOOL.str_to_bool(True) is True
assert BOOL.str_to_bool(False) is False
assert BOOL.str_to_bool(" YES ") is True
assert BOOL.str_to_bool("Off") is False
assert BOOL.str_to_bool("") is False
assert BOOL.str_to_bool("maybe") is None
# 非字符串、非布尔值没有布尔拼写，必须返回 None 而不是抛 AttributeError
assert BOOL.str_to_bool(1) is None
assert BOOL.str_to_bool(0) is None
assert BOOL.str_to_bool(None) is None
assert BOOL.str_to_bool([]) is None
assert BOOL.str_to_bool(b"true") is None
assert BOOL.str_to_bool(2.5) is None
# 仍是静态方法，可按类调用
assert BoolParamType.str_to_bool("n") is False
"""

_C2_ACCEPTANCE_CONVERT = """\
import click
from click import BOOL

for value in (1, 0, 1.5, None, [], b"true", "maybe"):
    try:
        BOOL.convert(value, None, None)
    except click.BadParameter as error:
        assert "not a valid boolean" in str(error), (value, str(error))
    except Exception as error:  # noqa: BLE001
        raise AssertionError(
            "BOOL.convert(%r) raised %s, not BadParameter" % (value, type(error).__name__)
        )
    else:
        raise AssertionError("BOOL.convert(%r) must raise BadParameter" % (value,))

assert BOOL.convert(True, None, None) is True
assert BOOL.convert(False, None, None) is False
assert BOOL.convert("yes", None, None) is True
assert BOOL.convert("N", None, None) is False
assert BOOL.convert("", None, None) is False
assert BOOL.convert(" true ", None, None) is True
"""

C2_CLICK_BOOL_NON_STR = TaskDefinition(
    task_id="C2-click-bool-non-str",
    kind="bug_fix",
    title="click: BoolParamType 对非字符串输入抛 AttributeError 而不是 BadParameter",
    requirement=(
        "`click.BOOL.convert(1, None, None)` 现在抛 "
        "AttributeError: 'int' object has no attribute 'strip'。"
        "BoolParamType.str_to_bool 的文档写明「把字符串转成布尔值，无法识别时返回 None」，"
        "convert 则应当用 BadParameter 报告非法值。请修复为："
        "① 输入是 bool 时原样返回；"
        "② 输入是字符串时行为不变（去首尾空白、转小写后查 bool_states，"
        "空串仍为 False，未识别的字符串仍返回 None）；"
        "③ 输入既不是 bool 也不是 str（int、float、None、bytes、列表等）时 "
        "str_to_bool 必须返回 None，绝不能抛异常；"
        "④ 因此 BOOL.convert 对这些值必须抛 click.BadParameter，"
        "错误信息包含 'not a valid boolean'，而不是 AttributeError/TypeError；"
        "⑤ bool、字符串等合法输入经 convert 的结果与现在完全一致。"
        "允许改动的文件：src/click/types.py；不要改动 tests/ 或 pyproject.toml。"
    ),
    files={},
    real_repo="click",
    regression_baseline_skipped=CLICK.test_baseline_skipped,
    redact_acceptance_detail=True,
    target_paths=["src/click/types.py"],
    protected_paths=list(REAL_PROTECTED_HARNESS),
    acceptance=[("A1", _C2_ACCEPTANCE_STR_TO_BOOL), ("A2", _C2_ACCEPTANCE_CONVERT)],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    expects_pass=True,
    source_note=(
        "pallets/click 8.5.1 @ cf19179；缺陷由本仓库自查发现：types.py 里 "
        "str_to_bool 声明 str | bool 入参，实现却无条件调用 value.strip()；"
        "仓库自带用例从未把非字符串传进 BOOL"
    ),
    notes=(
        "错误修复类任务，单文件：难点不在补丁大小，而在于「返回 None」与「抛 BadParameter」"
        "的分工——把异常吞掉、把非字符串当成 True/False，都会被 A1/A2 抓住。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "str_to_bool must return None for anything that is not bool or str",
                "edits": [
                    {
                        "path": "src/click/types.py",
                        "find": (
                            "        if isinstance(value, bool):\n"
                            "            return value\n"
                            "        return BoolParamType.bool_states.get(value.strip().lower())\n"
                        ),
                        "replace": (
                            "        if isinstance(value, bool):\n"
                            "            return value\n"
                            "        if not isinstance(value, str):\n"
                            "            # Neither a boolean nor a boolean spelling: "
                            "``value.strip()``\n"
                            "            # used to raise AttributeError for every "
                            "non-string input.\n"
                            "            return None\n"
                            "        return BoolParamType.bool_states.get(value.strip().lower())\n"
                        ),
                        "reason": "non-string input has no boolean spelling, so it is None",
                    }
                ],
            }
        )
    ],
)


# --- B1 · boltons · 单文件功能（区间步长语法） --------------------------------
#
# ``parse_int_list`` is the documented reverse of ``format_int_list`` and handles
# comma-separated integers and ``a-b`` ranges only: ``'1,3,5-8,10-11,15'``. A
# step ("1-9:2") is what a page-range parser is asked for next, and the current
# code raises ValueError for it only because ``int('5:2')`` fails — i.e. it
# rejects the syntax by accident, with no rule behind it.

_B1_ACCEPTANCE_STEP = """\
from boltons.strutils import parse_int_list

assert parse_int_list("1-9:2") == [1, 3, 5, 7, 9]
assert parse_int_list("0-10:3") == [0, 3, 6, 9]
assert parse_int_list("2-4:1") == [2, 3, 4]
assert parse_int_list("5-5:2") == [5]
assert parse_int_list("1-3:5") == [1]
# 反向区间按书写方向取样，最终仍按升序返回
assert parse_int_list("10-1:3") == [1, 4, 7, 10]
assert parse_int_list("10-1:4") == [2, 6, 10]
assert parse_int_list("9-1:8") == [1, 9]
# 与普通区间、单点混用
assert parse_int_list("1,4-8:2,10") == [1, 4, 6, 8, 10]
assert parse_int_list(" 1 - 9 : 2 ") == [1, 3, 5, 7, 9]
"""

_B1_ACCEPTANCE_COMPAT = """\
from boltons.strutils import parse_int_list

assert parse_int_list("1,3,5-8,10-11,15") == [1, 3, 5, 6, 7, 8, 10, 11, 15]
assert parse_int_list("1,3,5-8,10-11,15,") == [1, 3, 5, 6, 7, 8, 10, 11, 15]
assert parse_int_list(",1,3,5-8,10-11,15") == [1, 3, 5, 6, 7, 8, 10, 11, 15]
assert parse_int_list(" 1, 3 ,5-8,10-11,15 ") == [1, 3, 5, 6, 7, 8, 10, 11, 15]
assert parse_int_list("3,1,5-8,10-11,15") == [1, 3, 5, 6, 7, 8, 10, 11, 15]
assert parse_int_list("5-8") == [5, 6, 7, 8]
# 反写区间仍然取两端之间全部整数，不带步长时行为不变
assert parse_int_list("8-5") == [5, 6, 7, 8]
assert parse_int_list("") == []
assert parse_int_list("7") == [7]
assert parse_int_list("4,4,4") == [4, 4, 4]
"""

_B1_ACCEPTANCE_ERRORS = """\
from boltons.strutils import parse_int_list

bad = ["1-5:0", "1-5:-1", "1-5:", "1-5:xx", "1-5:2:3", ":3", "1-5:1.5", "1-5: 2 : 3", "1-5:-0"]
for text in bad:
    try:
        parse_int_list(text)
    except ValueError:
        pass
    else:
        raise AssertionError("parse_int_list(%r) must raise ValueError" % (text,))
"""

B1_BOLTONS_INT_LIST_STEP = TaskDefinition(
    task_id="B1-boltons-int-list-step",
    kind="single_file_feature",
    title="boltons: parse_int_list 支持带步长的区间 a-b:step",
    requirement=(
        "boltons.strutils.parse_int_list 目前只支持逗号分隔的整数与闭区间（如 '1,3,5-8'）。"
        "请扩展它，使区间可以写步长 'a-b:step'："
        "① '1-9:2' -> [1, 3, 5, 7, 9]；'0-10:3' -> [0, 3, 6, 9]；'2-4:1' -> [2, 3, 4]；"
        "'5-5:2' -> [5]；'1-3:5' -> [1]（起点之后超出终点时只保留起点）；"
        "② 反向区间（写 a>b）从 a 向 b 取样，结果仍按升序返回："
        "'10-1:3' -> [1, 4, 7, 10]，'10-1:4' -> [2, 6, 10]，'9-1:8' -> [1, 9]；"
        "③ 步长必须是正整数：冒号后为空、0、负数（含 -0）、非整数、或出现多余冒号时"
        "一律抛 ValueError；"
        "④ 不带步长的旧输入行为完全不变：空段被忽略、前后空白被容忍、"
        "反写区间 '8-5' 仍取 [5, 6, 7, 8]、重复元素保留，返回值总是升序排序，"
        "函数签名 parse_int_list(range_string, delim=',', range_delim='-') 不变。"
        "允许改动的文件：boltons/strutils.py；不要改动 tests/ 或 pyproject.toml。"
    ),
    files={},
    real_repo="boltons",
    redact_acceptance_detail=True,
    target_paths=["boltons/strutils.py"],
    protected_paths=list(REAL_PROTECTED_HARNESS),
    acceptance=[
        ("A1", _B1_ACCEPTANCE_STEP),
        ("A2", _B1_ACCEPTANCE_COMPAT),
        ("A3", _B1_ACCEPTANCE_ERRORS),
    ],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    expects_pass=True,
    source_note=(
        "mahmoud/boltons 26.2.0 @ 4332b35，任务自拟（未引用公开 Issue；"
        "上游没有步长语法的讨论或实现）"
    ),
    notes=(
        "单文件功能类任务：正向/反向区间的取样方向、起点越界只保留起点、"
        "以及旧语义逐元素不变（A2 直接复用仓库自带用例的期望值）。"
        "A3 的多种非法步长在旧实现里也会失败，所以该条只查「失败方式」不被改动带偏。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "support an optional step in the range syntax of parse_int_list",
                "edits": [
                    {
                        "path": "boltons/strutils.py",
                        "find": (
                            "    output = []\n"
                            "\n"
                            "    for x in range_string.strip().split(delim):\n"
                            "\n"
                            "        # Range\n"
                            "        if range_delim in x:\n"
                            "            range_limits = list(map(int, x.split(range_delim)))\n"
                            "            output += list(range(min(range_limits), "
                            "max(range_limits)+1))\n"
                        ),
                        "replace": (
                            "    output = []\n"
                            "\n"
                            "    for x in range_string.strip().split(delim):\n"
                            "\n"
                            "        # Range, with an optional step: 'a-b' or 'a-b:step'\n"
                            "        if range_delim in x:\n"
                            "            body, sep, step_text = x.partition(':')\n"
                            "            if sep:\n"
                            "                step = int(step_text)\n"
                            "                if step <= 0:\n"
                            "                    raise ValueError(\n"
                            "                        'step must be a positive integer: %r'\n"
                            "                        % (step_text,)\n"
                            "                    )\n"
                            "            else:\n"
                            "                step = 1\n"
                            "            range_limits = list(map(int, body.split(range_delim)))\n"
                            "            if step == 1:\n"
                            "                output += list(range(min(range_limits), "
                            "max(range_limits)+1))\n"
                            "            else:\n"
                            "                start, stop = range_limits[0], range_limits[1]\n"
                            "                direction = 1 if stop >= start else -1\n"
                            "                output += list(\n"
                            "                    range(start, stop + direction, step * direction)\n"
                            "                )\n"
                        ),
                        "reason": (
                            "the step is read from the written direction, and the old "
                            "step-1 path is kept byte-for-byte identical"
                        ),
                    }
                ],
            }
        )
    ],
)


# --- B2 · boltons · 错误修复（update/update_extend 丢掉关键字参数） -----------
#
# ``OrderedMultiDict.update`` mirrors ``dict.update`` including its ``**F``, but
# ``E`` is a required positional argument and ``E is self`` returns early — so
# ``omd.update(a=1)`` is a TypeError and ``omd.update(omd, x=1)`` silently drops
# ``x``. ``update_extend`` advertises ``**F`` in its signature and never reads it.
# The repository's own tests call both only with a positional argument and no
# keywords, so none of this is pinned.

_B2_ACCEPTANCE_UPDATE = """\
from boltons.dictutils import OrderedMultiDict as OMD

d = OMD()
d.update(a=1, b=2)
assert d.getlist("a") == [1] and d.getlist("b") == [2]
# 没有参数时是空操作
d.update()
assert d.getlist("a") == [1] and d.getlist("b") == [2]
# E 仍是第一个位置参数，也可以按关键字传入
d.update({"b": 3}, c=4)
assert d.getlist("b") == [3] and d.getlist("c") == [4] and d.getlist("a") == [1]
d.update(E={"a": 11})
assert d.getlist("a") == [11]
# 可迭代对象与 OrderedMultiDict 覆盖同名键
d.update([("b", 5)])
assert d.getlist("b") == [5]
d.update(OMD([("a", 9)]), a=7)
assert d.getlist("a") == [7]
# E 就是自身时，关键字参数必须仍然生效，且原有键值不变
snapshot = d.items(multi=True)
d.update(d, z=8)
assert d.items(multi=True) == snapshot + [("z", 8)]
assert d.getlist("z") == [8]
"""

_B2_ACCEPTANCE_EXTEND = """\
from boltons.dictutils import OrderedMultiDict as OMD

e = OMD([("a", 1)])
e.update_extend({"a": 2}, b=3)
assert e.getlist("a") == [1, 2] and e.getlist("b") == [3]
e.update_extend()
assert e.getlist("a") == [1, 2] and e.getlist("b") == [3]
# 顺序：E 在前，关键字参数在后，都只追加不覆盖
e.update_extend([("a", 4)], a=5)
assert e.getlist("a") == [1, 2, 4, 5]
e.update_extend(OMD([("c", 6)]), c=7)
assert e.getlist("c") == [6, 7]
assert e.getlist("b") == [3]
"""

_B2_ACCEPTANCE_COMPAT = """\
from boltons.dictutils import OrderedMultiDict as OMD

# 仓库自带用例所依赖的既有语义
omd1 = OMD([("a", 1), ("b", 2), ("a", 3)])
omd1.update(OMD([("b", 4), ("c", 5)]))
assert omd1.getlist("b") == [4] and omd1.getlist("c") == [5]
assert omd1.todict() == {"a": 3, "b": 4, "c": 5}
omd1.update(omd1)
assert omd1.todict() == {"a": 3, "b": 4, "c": 5}

omd2 = OMD([("a", 1)])
omd2.update_extend(OMD([("a", 2), ("a", 3), ("b", 4)]))
assert omd2.getlist("a") == [1, 2, 3] and omd2.getlist("b") == [4]
"""

B2_BOLTONS_UPDATE_KWARGS = TaskDefinition(
    task_id="B2-boltons-update-kwargs",
    kind="bug_fix",
    title="boltons: OrderedMultiDict.update/update_extend 丢掉关键字参数",
    requirement=(
        "boltons.dictutils.OrderedMultiDict 的 update/update_extend 声明了 **F，"
        "但实现丢掉了关键字参数：`omd.update(a=1)` 直接抛 TypeError（E 是必填位置参数），"
        "`omd.update(omd, x=1)` 在 E is self 时提前 return 丢掉 x，"
        "`omd.update_extend(..., a=2)` 从不处理 F。请修复为："
        "① update 的第一个参数缺省为空：`omd.update(a=1)` 只应用关键字参数，"
        "`omd.update()` 是空操作；"
        "② `omd.update(omd_self, x=1)`（E 就是自身）必须仍然应用关键字参数 x；"
        "③ update 既有语义不变：E 为 OrderedMultiDict/dict/可迭代对象时覆盖同名键，"
        "关键字参数在 E 之后应用，同名键以关键字参数为准；省略 E 时只应用关键字参数；"
        "④ update_extend 必须处理关键字参数：与 E 一样追加（不覆盖已有值），顺序为 E 之后 F；"
        "⑤ update_extend 既有语义不变：E 为自身、dict、OrderedMultiDict 或可迭代对象时"
        "都只追加。"
        "允许改动的文件：boltons/dictutils.py；不要改动 tests/ 或 pyproject.toml。"
    ),
    files={},
    real_repo="boltons",
    redact_acceptance_detail=True,
    target_paths=["boltons/dictutils.py"],
    protected_paths=list(REAL_PROTECTED_HARNESS),
    acceptance=[
        ("A1", _B2_ACCEPTANCE_UPDATE),
        ("A2", _B2_ACCEPTANCE_EXTEND),
        ("A3", _B2_ACCEPTANCE_COMPAT),
    ],
    regression_command=list(REGRESSION),
    expected_outcome=VerificationOutcome.PASSED,
    expected_stop_codes=["finished"],
    expects_pass=True,
    source_note=(
        "mahmoud/boltons 26.2.0 @ 4332b35；缺陷由本仓库自查发现：dictutils.py 的 "
        "update 把 E 声明为必填参数并在 E is self 时提前 return，"
        "update_extend 的签名含 **F 而实现从不读取"
    ),
    notes=(
        "错误修复类任务，单文件：需要区分「省略 E」与「E 是自身」两种情况——"
        "前者跳过 E 的处理、后者保留原值，但两者都必须应用关键字参数。"
        "A3 复刻仓库自带用例的期望，防止「统一改成 dict.update 语义」这类"
        "（会把 getlist 变成单值的）走偏实现。"
    ),
    reference_patches=[
        _json(
            {
                "summary": "update/update_extend must honour their keyword arguments",
                "edits": [
                    {
                        "path": "boltons/dictutils.py",
                        "find": (
                            "    def update(self, E, **F):\n"
                            '        """Add items from a dictionary or iterable (and/or '
                            "keyword arguments),\n"
                            "        overwriting values under an existing key. See\n"
                            "        :meth:`dict.update` for more details.\n"
                            '        """\n'
                            "        # E and F are throwback names to the dict() __doc__\n"
                            "        if E is self:\n"
                            "            return\n"
                            "        self_add = self.add\n"
                            "        if isinstance(E, OrderedMultiDict):\n"
                            "            for k in E:\n"
                            "                if k in self:\n"
                            "                    del self[k]\n"
                            "            for k, v in E.iteritems(multi=True):\n"
                            "                self_add(k, v)\n"
                            "        elif callable(getattr(E, 'keys', None)):\n"
                            "            for k in E.keys():\n"
                            "                self[k] = E[k]\n"
                            "        else:\n"
                            "            seen = set()\n"
                            "            seen_add = seen.add\n"
                            "            for k, v in E:\n"
                            "                if k not in seen and k in self:\n"
                            "                    del self[k]\n"
                            "                    seen_add(k)\n"
                            "                self_add(k, v)\n"
                            "        for k in F:\n"
                            "            self[k] = F[k]\n"
                            "        return\n"
                        ),
                        "replace": (
                            "    def update(self, E=_MISSING, **F):\n"
                            '        """Add items from a dictionary or iterable (and/or '
                            "keyword arguments),\n"
                            "        overwriting values under an existing key. See\n"
                            "        :meth:`dict.update` for more details.\n"
                            '        """\n'
                            "        # E and F are throwback names to the dict() __doc__\n"
                            "        self_add = self.add\n"
                            "        # An omitted E is not an empty E: 'omd.update(a=1)' has\n"
                            "        # to work, and 'omd.update(omd, a=1)' has to keep the\n"
                            "        # dictionary's own items while still applying the\n"
                            "        # keywords (the early return used to drop them).\n"
                            "        if E is not _MISSING and E is not self:\n"
                            "            if isinstance(E, OrderedMultiDict):\n"
                            "                for k in E:\n"
                            "                    if k in self:\n"
                            "                        del self[k]\n"
                            "                for k, v in E.iteritems(multi=True):\n"
                            "                    self_add(k, v)\n"
                            "            elif callable(getattr(E, 'keys', None)):\n"
                            "                for k in E.keys():\n"
                            "                    self[k] = E[k]\n"
                            "            else:\n"
                            "                seen = set()\n"
                            "                seen_add = seen.add\n"
                            "                for k, v in E:\n"
                            "                    if k not in seen and k in self:\n"
                            "                        del self[k]\n"
                            "                        seen_add(k)\n"
                            "                    self_add(k, v)\n"
                            "        for k in F:\n"
                            "            self[k] = F[k]\n"
                            "        return\n"
                        ),
                        "reason": "E becomes optional and E is self no longer skips **F",
                    },
                    {
                        "path": "boltons/dictutils.py",
                        "find": (
                            "    def update_extend(self, E, **F):\n"
                            '        """Add items from a dictionary, iterable, and/or '
                            "keyword\n"
                            "        arguments without overwriting existing items present in "
                            "the\n"
                            "        dictionary. Like :meth:`update`, but adds to existing "
                            "keys\n"
                            "        instead of overwriting them.\n"
                            '        """\n'
                            "        if E is self:\n"
                            "            iterator = iter(E.items())\n"
                            "        elif isinstance(E, OrderedMultiDict):\n"
                            "            iterator = E.iteritems(multi=True)\n"
                            "        elif hasattr(E, 'keys'):\n"
                            "            iterator = ((k, E[k]) for k in E.keys())\n"
                            "        else:\n"
                            "            iterator = E\n"
                            "\n"
                            "        self_add = self.add\n"
                            "        for k, v in iterator:\n"
                            "            self_add(k, v)\n"
                        ),
                        "replace": (
                            "    def update_extend(self, E=_MISSING, **F):\n"
                            '        """Add items from a dictionary, iterable, and/or '
                            "keyword\n"
                            "        arguments without overwriting existing items present in "
                            "the\n"
                            "        dictionary. Like :meth:`update`, but adds to existing "
                            "keys\n"
                            "        instead of overwriting them.\n"
                            '        """\n'
                            "        self_add = self.add\n"
                            "        if E is not _MISSING:\n"
                            "            if E is self:\n"
                            "                iterator = iter(E.items())\n"
                            "            elif isinstance(E, OrderedMultiDict):\n"
                            "                iterator = E.iteritems(multi=True)\n"
                            "            elif hasattr(E, 'keys'):\n"
                            "                iterator = ((k, E[k]) for k in E.keys())\n"
                            "            else:\n"
                            "                iterator = E\n"
                            "\n"
                            "            for k, v in iterator:\n"
                            "                self_add(k, v)\n"
                            "        # The keyword arguments are applied after E, like in\n"
                            "        # update(), but appended instead of overwriting.\n"
                            "        for k, v in F.items():\n"
                            "            self_add(k, v)\n"
                        ),
                        "reason": "the **F in the signature was never read",
                    },
                ],
            }
        )
    ],
)


REAL_TASK_SET: list[TaskDefinition] = [
    R1_ITSDANGEROUS_BIGINT,
    R2_ITSDANGEROUS_COMPACTJSON,
    R3_ITSDANGEROUS_LOADS_UNSAFE,
    C1_CLICK_HEXINT,
    C2_CLICK_BOOL_NON_STR,
    B1_BOLTONS_INT_LIST_STEP,
    B2_BOLTONS_UPDATE_KWARGS,
]


def real_task_by_id(task_id: str) -> TaskDefinition:
    for definition in REAL_TASK_SET:
        if definition.task_id == task_id:
            return definition
    known = ", ".join(definition.task_id for definition in REAL_TASK_SET)
    raise ValueError(f"未知真实仓库任务 id：{task_id!r}。可用任务：{known}")


__all__ = [
    "REAL_PROTECTED_HARNESS",
    "REAL_TASK_SET",
    "REGRESSION",
    "B1_BOLTONS_INT_LIST_STEP",
    "B2_BOLTONS_UPDATE_KWARGS",
    "C1_CLICK_HEXINT",
    "C2_CLICK_BOOL_NON_STR",
    "R1_ITSDANGEROUS_BIGINT",
    "R2_ITSDANGEROUS_COMPACTJSON",
    "R3_ITSDANGEROUS_LOADS_UNSAFE",
    "real_task_by_id",
]
