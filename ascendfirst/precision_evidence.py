"""Read two saved outputs and report their differences without granting correctness."""

import ast
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from itertools import product
import json
import math
import re
import struct


MAX_TENSOR_BYTES = 2_000_000
MAX_TENSOR_ELEMENTS = 250_000
MAX_EXAMPLES = 20
_MAX_RANK = 8
_MAX_HEADER_BYTES = 4096
_NPY_MAGIC = b"\x93NUMPY"
_DTYPES = {
    "b1": ("bool", "?"),
    "i1": ("int8", "b"), "i2": ("int16", "h"), "i4": ("int32", "i"), "i8": ("int64", "q"),
    "u1": ("uint8", "B"), "u2": ("uint16", "H"), "u4": ("uint32", "I"), "u8": ("uint64", "Q"),
    "f2": ("float16", "e"), "f4": ("float32", "f"), "f8": ("float64", "d"),
}
_NAMED_DTYPES = {name: code for code, (name, _) in _DTYPES.items()}
_LIMITATIONS = (
    "These differences describe only the supplied values. The comparison does not authenticate their producer, "
    "input, execution mode or reference independence.",
    "Nonfinite pairs are classified separately. Special-value acceptance and formal correctness remain project decisions.",
)


class _InputError(ValueError):
    def __init__(self, code, message, next_step, *, status="invalid"):
        super().__init__(message)
        self.code = code
        self.next_step = next_step
        self.status = status

    def receipt(self):
        return {"status": self.status, "code": self.code, "error": str(self), "next_step": self.next_step}


def _too_large():
    return _InputError("tensor_too_large", "The supplied tensor exceeds the offline comparison limits.",
                       "Compare matching slices and retain their offsets, or use the project's existing verifier.")


def _invalid_shape():
    return _InputError("invalid_shape", "A tensor shape must have at most eight nonnegative integer dimensions.",
                       "Provide an explicit shape such as [2, 513] for raw bytes.")


def _shape(value):
    if type(value) not in (list, tuple) or len(value) > _MAX_RANK:
        raise _invalid_shape()
    for dimension in value:
        if type(dimension) is not int or dimension < 0:
            raise _invalid_shape()
        if dimension > MAX_TENSOR_ELEMENTS:
            raise _too_large()
    if math.prod(value) > MAX_TENSOR_ELEMENTS:
        raise _too_large()
    return tuple(value)


def _format(dtype, *, raw=False):
    if raw and isinstance(dtype, str) and dtype in _NAMED_DTYPES:
        dtype = "<" + _NAMED_DTYPES[dtype]
    if raw and isinstance(dtype, str) and dtype in _DTYPES:
        dtype = "<" + dtype
    if isinstance(dtype, str) and re.fullmatch(r"[<>|][biuf][1248]", dtype):
        order, code = dtype[0], dtype[1:]
        if code in _DTYPES and (order != "|" or code[1] == "1"):
            name, spec = _DTYPES[code]
            unpack = struct.Struct((">" if order == ">" else "<") + spec)
            return name, unpack, "not_applicable" if unpack.size == 1 else "big" if order == ">" else "little"
    raise _InputError(
        "unsupported_dtype", "The comparison supports bool, signed/unsigned integers and float16/32/64.",
        "Export object, structured, complex or other arrays as supported numeric values while preserving their meaning. "
        "For raw bytes supply the dtype and its byte order.", status="unsupported",
    )


def _npy(payload):
    version = payload[6:8]
    if version not in (b"\x01\x00", b"\x02\x00", b"\x03\x00"):
        raise _InputError("unsupported_npy_version", "The NumPy header version is unsupported.",
                          "Export a NumPy v1, v2 or v3 numeric array without pickle.", status="unsupported")
    start = 10 if version[0] == 1 else 12
    size = int.from_bytes(payload[8:start], "little")
    end = start + size
    try:
        if size == 0 or size > _MAX_HEADER_BYTES or end > len(payload) or payload[end - 1] != 10:
            raise ValueError("invalid header length")
        encoding = "utf-8" if version[0] == 3 else "latin-1"
        header = ast.literal_eval(payload[start:end].decode(encoding).strip())
        if (type(header) is not dict or header.keys() != {"descr", "fortran_order", "shape"}
                or type(header["fortran_order"]) is not bool or type(header["shape"]) is not tuple):
            raise ValueError("invalid header fields")
    except (ValueError, SyntaxError, RecursionError):
        raise _InputError("invalid_npy_header", "The NumPy array header is malformed or too large.",
                          "Export and supply the complete numeric .npy file.") from None
    dtype, unpack, byte_order = _format(header["descr"])
    shape = _shape(header["shape"])
    return _binary(payload, end, shape, dtype, unpack, byte_order, header["fortran_order"], "npy")


@dataclass
class _Tensor:
    identity: dict
    values: object

    @property
    def shape(self):
        return tuple(self.identity["shape"])


@dataclass(frozen=True)
class SavedOutput:
    data: bytes
    format: str


def _fortran_values(data, shape, unpack):
    strides = [math.prod(shape[:axis]) for axis in range(len(shape))]
    for coordinates in product(*(range(dimension) for dimension in shape)):
        position = sum(index * stride for index, stride in zip(coordinates, strides))
        yield unpack.unpack_from(data, position * unpack.size)[0]


def _binary(payload, offset, shape, dtype, unpack, byte_order, fortran, kind):
    data = memoryview(payload)[offset:]
    if len(data) != math.prod(shape) * unpack.size:
        raise _InputError("payload_length_mismatch", "The byte length does not match the tensor shape and dtype.",
                          "Check the dtype, shape and completeness of the original output.")
    values = (_fortran_values(data, shape, unpack) if data and fortran and len(shape) > 1
              else (value for value, in unpack.iter_unpack(data)))
    return _Tensor({"format": kind, "dtype": dtype, "byte_order": byte_order, "shape": list(shape),
                    "order": "F" if fortran else "C", "sha256": sha256(payload).hexdigest(),
                    "identity_basis": "source_bytes", "bytes": len(payload)}, values)


def _array(value, source=None):
    leaves = []
    remaining = 2 * MAX_TENSOR_ELEMENTS

    def visit(item, depth):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise _too_large()
        if type(item) is list:
            if depth == _MAX_RANK:
                raise _invalid_shape()
            if len(item) > MAX_TENSOR_ELEMENTS:
                raise _too_large()
            if not item:
                return (0,)
            subarrays = iter(item)
            first_shape = visit(next(subarrays), depth + 1)
            for subarray in subarrays:
                if visit(subarray, depth + 1) != first_shape:
                    raise _InputError("ragged_array", "The supplied list has inconsistent dimensions.",
                                      "Supply a rectangular array of numeric values.")
            return (len(item), *first_shape)
        if type(item) not in (float, int, bool) or (type(item) is int and not -(1 << 63) <= item < (1 << 64)):
            raise _InputError("invalid_numeric_value", "Arrays must contain real numbers or booleans within supported limits.",
                              "Export the matching rectangular numeric outputs from the same input.")
        if len(leaves) >= MAX_TENSOR_ELEMENTS:
            raise _too_large()
        leaves.append(item)
        return ()

    if type(value) is not list:
        raise _InputError("invalid_tensor", "Inline and JSON outputs must be arrays.",
                          "Supply rectangular numeric arrays or two saved numeric outputs.")
    shape = _shape(visit(value, 0))
    kind = "json" if source is not None else "inline"
    if source is None:
        source = json.dumps(value, separators=(",", ":")).encode("utf-8")
    if len(source) > MAX_TENSOR_BYTES:
        raise _too_large()
    return _Tensor({"format": kind, "dtype": None, "shape": list(shape), "order": "C",
                    "sha256": sha256(source).hexdigest(),
                    "identity_basis": "source_bytes" if kind == "json" else "canonical_inline_json",
                    "bytes": len(source)}, iter(leaves))


def _read(value, dtype, shape):
    kind = None
    if isinstance(value, SavedOutput):
        kind, value = value.format, value.data
    if type(value) is list:
        return _array(value)
    if type(value) is not bytes:
        raise _InputError("invalid_tensor", "The source must contain a numeric array or bytes.",
                          "Supply rectangular numeric arrays or two saved numeric outputs.")
    if len(value) > MAX_TENSOR_BYTES:
        raise _too_large()
    if kind in (None, "npy") and value.startswith(_NPY_MAGIC):
        return _npy(value)
    if kind == "npy":
        raise _InputError("invalid_npy_header", "The .npy file is missing its numeric array header.",
                          "Export and supply the complete numeric .npy file.")
    if kind == "raw" or (kind is None and dtype is not None):
        if dtype is None:
            raise _InputError("raw_dtype_required", "Raw binary needs a dtype and shape.",
                              "Supply both or export a self-describing numeric .npy file.")
        name, unpack, byte_order = _format(dtype, raw=True)
        if shape is None:
            raise _invalid_shape()
        return _binary(value, 0, _shape(shape), name, unpack, byte_order, False, "raw")
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        raise _InputError("unknown_tensor_format", "The bytes are neither a supported .npy file nor a JSON array.",
                          "Specify dtype and shape for raw bytes or export a supported numeric .npy or JSON array.",
                          status="unsupported") from None
    return _array(decoded, value)


def _tolerance(atol, rtol):
    if atol is None and rtol is None:
        return None
    values = []
    for value in (atol, rtol):
        if value is None:
            value = 0
        try:
            limit = float(value) if type(value) in (int, float) else math.nan
        except OverflowError:
            limit = math.inf
        if limit < 0 or not math.isfinite(limit):
            raise _InputError("invalid_tolerance", "The supplied tolerances must be finite nonnegative numbers.",
                              "Use the project's explicit atol or rtol, or omit both for exact-difference statistics.")
        values.append(limit)
    return {"atol": values[0], "rtol": values[1], "rule": "abs(actual - expected) > atol + rtol * abs(expected)"}


def _outside(expected, actual, error, tolerance, exact_error=None):
    limit = tolerance["atol"] + tolerance["rtol"] * abs(expected)
    exact_limit = type(expected) is int and abs(expected) > 2**53 and tolerance["rtol"] != 0
    if exact_error is None and not exact_limit and math.isfinite(error) and math.isfinite(limit):
        return error > limit
    if exact_error is None:
        exact_error = abs(Fraction(actual) - Fraction(expected))
    return exact_error > Fraction(tolerance["atol"]) + Fraction(tolerance["rtol"]) * abs(Fraction(expected))


def _needs_exact_mixed_arithmetic(left, right):
    # The integer can round to the float before subtraction, hiding a one-unit difference.
    return (type(left) is int and abs(left) > 2**53 and type(right) is float
            or type(right) is int and abs(right) > 2**53 and type(left) is float)


def _coordinate(index, shape):
    result = []
    for dimension in reversed(shape):
        index, coordinate = divmod(index, dimension)
        result.append(coordinate)
    return list(reversed(result))


def _display(value):
    if math.isfinite(value):
        return value
    if math.isnan(value):
        return "NaN"
    return "+Inf" if value > 0 else "-Inf"


def _difference(index, shape, expected, actual, *, error=None, outside=None, kind="finite_difference"):
    return {"coordinate": _coordinate(index, shape), "expected": _display(expected), "actual": _display(actual),
            "absolute_error": error if error is None or math.isfinite(error) else None,
            "outside_tolerance": outside, "kind": kind}


def _compare(expected, actual, tolerance, max_examples):
    counts = {"finite_pairs": 0, "differing_elements": 0, "outside_tolerance": 0 if tolerance else None,
              "matching_nan_pairs": 0, "matching_inf_pairs": 0, "nonfinite_mismatches": 0, "overflowed_differences": 0}
    examples = []
    first = first_outside = worst = None
    max_error = mean = 0
    shape = expected.shape
    for index, (reference, observed) in enumerate(zip(expected.values, actual.values, strict=True)):
        if not (math.isfinite(reference) and math.isfinite(observed)):
            if math.isnan(reference) and math.isnan(observed):
                counts["matching_nan_pairs"] += 1
                continue
            if reference == observed:
                counts["matching_inf_pairs"] += 1
                continue
            counts["nonfinite_mismatches"] += 1
            counts["differing_elements"] += 1
            if first is None or len(examples) < max_examples:
                row = _difference(index, shape, reference, observed, kind="nonfinite_mismatch")
                first = first or row
                if len(examples) < max_examples:
                    examples.append(row)
            continue
        counts["finite_pairs"] += 1
        exact_error = (abs(Fraction(observed) - Fraction(reference))
                       if _needs_exact_mixed_arithmetic(reference, observed) else None)
        error = abs(observed - reference) if exact_error is None else float(exact_error)
        if math.isfinite(error):
            mean += (error - mean) / counts["finite_pairs"]
        else:
            counts["overflowed_differences"] += 1
        if reference == observed:
            continue
        counts["differing_elements"] += 1
        outside = _outside(reference, observed, error, tolerance, exact_error) if tolerance else None
        if outside:
            counts["outside_tolerance"] += 1
        include = len(examples) < max_examples and (tolerance is None or outside)
        is_worst = worst is None or error > max_error
        if first is None or is_worst or include or (outside and first_outside is None):
            row = _difference(index, shape, reference, observed, error=error, outside=outside)
            first = first or row
            if outside and first_outside is None:
                first_outside = row
            if include:
                examples.append(row)
            if is_worst:
                max_error, worst = error, row
    summary = {"first": first, "first_outside_tolerance": first_outside, "worst_finite_pair": worst,
               "examples": examples, "max_absolute_error": None, "mean_absolute_error": None}
    if counts["finite_pairs"] and not counts["overflowed_differences"]:
        summary.update(max_absolute_error=max_error, mean_absolute_error=mean)
    return {**counts, "elements": math.prod(shape)}, summary


def compare_outputs(expected, actual, *, atol=None, rtol=None, dtype=None, shape=None, max_examples=8):
    """Compare saved outputs. Explicit dtype and shape apply to non-NPY byte sources only."""
    result = {"scope": "diagnostic_only", "limitations": list(_LIMITATIONS)}
    try:
        if type(max_examples) is not int or not 1 <= max_examples <= MAX_EXAMPLES:
            raise _InputError("invalid_example_limit", "The example limit must be between 1 and 20.",
                              "Use a lower limit and retain the input arrays for further analysis.")
        result["tolerance"] = tolerance = _tolerance(atol, rtol)
    except _InputError as error:
        return {**result, **error.receipt()}
    tensors = {}
    failures = []
    for side, value in (("expected", expected), ("actual", actual)):
        try:
            tensors[side] = _read(value, dtype, shape)
            result[side] = tensors[side].identity
        except _InputError as error:
            failures.append({"side": side, **error.receipt()})
    if failures:
        return {**result, **failures[0], "input_errors": failures}
    expected, actual = tensors["expected"], tensors["actual"]
    if expected.shape != actual.shape:
        return {**result, "status": "shape_mismatch", "coverage": None, "differences": None,
                "next_step": "Check the output shape, axis mapping and which values the artifacts contain."}
    coverage, differences = _compare(expected, actual, tolerance, max_examples)
    dtype_left, dtype_right = expected.identity["dtype"], actual.identity["dtype"]
    dtype_matches = dtype_left == dtype_right if dtype_left is not None and dtype_right is not None else None
    return {**result, "status": "ok", "dtype_matches": dtype_matches, "coverage": coverage, "differences": differences}
