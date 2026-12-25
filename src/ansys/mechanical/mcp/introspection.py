# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Object discovery, property change previews, and script checks.

The Mechanical-side scripts here inspect the connected session itself, so the
results always match the connected release instead of a bundled API snapshot.
They run in the Mechanical scripting engine, which is IronPython 2.7 for remote
sessions, so they avoid f-strings and annotations. Tool arguments reach them as
a base64-encoded JSON payload, which cannot break out of the script text.
"""

import ast
import base64
import difflib
import json
import secrets
import time
from typing import Any

from ansys.mechanical.mcp.errors import InvalidArgumentsError, StalePreviewError

#: Seconds a property change preview stays valid.
PREVIEW_TTL_SECONDS = 600

#: Maximum number of pending previews kept per server.
MAX_PENDING_PREVIEWS = 100

#: Maximum number of distinct API name chains checked per script.
MAX_CHECKED_CHAINS = 300

# Python 3 functions that are statements in the IronPython 2.7 engine. They are
# not looked up as names, because they are not names in that engine.
_STATEMENT_NAMES = frozenset({"print", "exec"})

_HELPERS = r"""
import base64
import json
import sys

import clr
import System

try:
    _mcp_text = (basestring,)
except NameError:
    _mcp_text = (str,)
# In IronPython 2.7, str() raises for .NET text with non-ASCII characters, such
# as an object named with an umlaut, and so does unicode() called through an
# alias. .NET strings already arrive as text, so keep them as they are.
def _mcp_str(value):
    if isinstance(value, _mcp_text):
        return value
    return u'{0}'.format(value)
try:
    _mcp_ints = (int, long)
except NameError:
    _mcp_ints = (int,)

_MCP_INT_RANGES = {
    'System.Byte': (0, 255),
    'System.SByte': (-128, 127),
    'System.Int16': (-32768, 32767),
    'System.UInt16': (0, 65535),
    'System.Int32': (-2147483648, 2147483647),
    'System.UInt32': (0, 4294967295),
    'System.Int64': (-9223372036854775808, 9223372036854775807),
    'System.UInt64': (0, 18446744073709551615),
}
_MCP_FLOAT_TYPES = ('System.Double', 'System.Single')
_MCP_EDITABLE_KINDS = ('bool', 'int', 'float', 'string', 'enum', 'quantity')
_MCP_DATA_MODEL_OBJECT = clr.GetClrType(Ansys.Mechanical.DataModel.Interfaces.IDataModelObject)
_MCP_FLAGS = clr.GetClrType(System.FlagsAttribute)
_MCP_OBSOLETE = clr.GetClrType(System.ObsoleteAttribute)


def _mcp_payload(text):
    return json.loads(base64.b64decode(text).decode('utf-8'))


def _mcp_error(code, message, details=None):
    return {'success': False, 'error_code': code, 'error': message, 'details': details or {}}


def _mcp_context():
    try:
        import platform
        engine = platform.python_implementation()
    except Exception:
        engine = 'IronPython' if 'IronPython' in sys.version else 'Python'
    try:
        version = str(ExtAPI.DataModel.Project.ProductVersion)
    except Exception:
        version = None
    return {
        'product_version': version,
        'python_engine': '{0} {1}.{2}.{3}'.format(engine, *tuple(sys.version_info[:3])),
    }


def _mcp_type_name(clr_type):
    try:
        if clr_type.IsGenericType:
            arguments = ', '.join([_mcp_type_name(a) for a in clr_type.GetGenericArguments()])
            return clr_type.Name.split('`')[0] + '[' + arguments + ']'
        return str(clr_type.Name)
    except Exception:
        return str(clr_type)


def _mcp_kind(property_type):
    # Classify by the declared .NET type, so values are never read to decide.
    underlying = System.Nullable.GetUnderlyingType(property_type)
    clr_type = property_type if underlying is None else underlying
    name = clr_type.FullName or clr_type.Name
    if name == 'System.Boolean':
        kind = 'bool'
    elif name in _MCP_INT_RANGES:
        kind = 'int'
    elif name in _MCP_FLOAT_TYPES:
        kind = 'float'
    elif name == 'System.String':
        kind = 'string'
    elif clr_type.IsEnum:
        kind = 'enum'
    elif name == 'Ansys.Core.Units.Quantity':
        kind = 'quantity'
    elif _MCP_DATA_MODEL_OBJECT.IsAssignableFrom(clr_type):
        kind = 'object'
    else:
        kind = 'other'
    return clr_type, kind, underlying is not None


def _mcp_number(value):
    value = float(value)
    if value != value or value in (float('inf'), float('-inf')):
        return str(value)
    return value


def _mcp_summary(obj):
    entry = {}
    for key, read in (
        ('object_id', lambda o: int(o.ObjectId)),
        ('name', lambda o: _mcp_str(o.Name)),
        ('category', lambda o: str(o.DataModelObjectCategory)),
        ('state', lambda o: str(o.ObjectState)),
    ):
        try:
            entry[key] = read(obj)
        except Exception:
            entry[key] = None
    return entry


def _mcp_value(value, kind):
    if value is None:
        return None
    if kind == 'bool':
        return bool(value)
    if kind == 'int':
        return int(value)
    if kind == 'float':
        return _mcp_number(value)
    if kind == 'string':
        return value if isinstance(value, _mcp_text) else _mcp_str(value)
    if kind == 'enum':
        return str(value)
    if kind == 'quantity':
        return {'value': _mcp_number(value.Value), 'unit': _mcp_str(value.Unit)}
    if kind == 'object':
        return _mcp_summary(value)
    return None


def _mcp_is_flags(clr_type):
    return len(clr_type.GetCustomAttributes(_MCP_FLAGS, False)) > 0


def _mcp_properties(obj):
    # Public, non-indexed API properties by name. Reflection can list a name
    # twice (an override and its base), so only the first is kept.
    found = {}
    for info in obj.GetType().GetProperties():
        if info.Name in found or info.Name == 'InternalObject':
            continue
        if info.GetIndexParameters().Length:
            continue
        found[info.Name] = info
    return found


def _mcp_writable(info):
    return bool(info.CanWrite and info.GetSetMethod() is not None)
"""

_FIND_OBJECTS = r"""
import hashlib

def _mcp_find_objects(args):
    parent_id = args.get('parent_id')
    if parent_id is None:
        root = ExtAPI.DataModel.Project
    else:
        root = DataModel.GetObjectById(parent_id)
        if root is None:
            return _mcp_error('not_found', 'No object has ID {0}.'.format(parent_id))
    category = args.get('category')
    if category:
        names = list(System.Enum.GetNames(clr.GetClrType(DataModelObjectCategory)))
        lookup = dict((n.lower(), n) for n in names)
        if category.lower() not in lookup:
            return _mcp_error(
                'invalid_arguments',
                'Unknown object category {0}.'.format(category),
                {'candidates': names},
            )
        category = lookup[category.lower()]
    needle = (args.get('name_contains') or '').lower()
    max_depth = args.get('max_depth')
    limit = args['limit']
    offset = args.get('offset', 0)
    fingerprint = hashlib.sha256()
    identities = []
    matches = []
    total = 0
    counts = {}
    stack = [(root, 0, None)]
    while stack:
        obj, depth, parent_path = stack.pop()
        entry = _mcp_summary(obj)
        name = entry['name'] or ''
        path = name if parent_path is None else parent_path + ' > ' + name
        key = str(entry['category'])
        counts[key] = counts.get(key, 0) + 1
        try:
            children = list(obj.Children)
        except Exception:
            children = []
        if (not category or entry['category'] == category) and (
            not needle or needle in name.lower()
        ):
            total += 1
            identities.append([entry['object_id'], name, entry['category'], path])
            if len(identities) == 128:
                fingerprint.update(json.dumps(identities, ensure_ascii=False).encode('utf-8'))
                identities = []
            if total > offset and len(matches) < limit:
                entry['path'] = path
                entry['depth'] = depth
                entry['child_count'] = len(children)
                matches.append(entry)
        if max_depth is None or depth < max_depth:
            for child in reversed(children):
                stack.append((child, depth + 1, path))
    if identities:
        fingerprint.update(json.dumps(identities, ensure_ascii=False).encode('utf-8'))
    result = {
        'success': True,
        'root': _mcp_summary(root),
        'match_count': total,
        'returned_count': len(matches),
        'truncated': total > offset + len(matches),
        'offset': offset,
        'next_offset': offset + len(matches) if offset + len(matches) < total else None,
        'result_fingerprint': fingerprint.hexdigest(),
        'paging_note': 'Keep filters unchanged and restart if result_fingerprint changes.',
        'objects': matches,
        'category_counts': counts,
    }
    result.update(_mcp_context())
    return result
"""

_DESCRIBE_OBJECT = r"""

def _mcp_describe_object(args):
    obj = DataModel.GetObjectById(args['object_id'])
    if obj is None:
        return _mcp_error('not_found', 'No object has ID {0}.'.format(args['object_id']))
    reflected = _mcp_properties(obj)
    details = {}
    gui_only = []
    try:
        visible = list(obj.VisibleProperties)
    except Exception:
        visible = []
    for prop in visible:
        try:
            api_name = prop.APIName
            item = {
                'caption': _mcp_str(prop.Caption),
                'display': _mcp_str(prop.StringValue),
                'read_only': bool(prop.ReadOnly),
            }
        except Exception:
            continue
        if api_name and api_name in reflected:
            details.setdefault(api_name, item)
        else:
            item['api_name'] = api_name or None
            gui_only.append(item)

    names = sorted(reflected)
    if args['details_only']:
        names = [n for n in names if n in details]
    needle = (args.get('name_contains') or '').lower()
    if needle:
        names = [
            n for n in names
            if needle in n.lower() or needle in details.get(n, {}).get('caption', '').lower()
        ]
        gui_only = [g for g in gui_only if needle in g['caption'].lower()]

    properties = []
    for name in names:
        info = reflected[name]
        clr_type, kind, nullable = _mcp_kind(info.PropertyType)
        entry = {
            'name': name,
            'type': _mcp_type_name(clr_type),
            'kind': kind,
            'writable': _mcp_writable(info),
        }
        if nullable:
            entry['nullable'] = True
        try:
            if info.IsDefined(_MCP_OBSOLETE, True):
                entry['obsolete'] = True
        except Exception:
            pass
        detail = details.get(name)
        if detail is not None:
            entry['caption'] = detail['caption']
            entry['display'] = detail['display']
            entry['read_only_in_details'] = detail['read_only']
        flags = False
        if kind == 'enum':
            entry['enum_values'] = list(System.Enum.GetNames(clr_type))
            flags = _mcp_is_flags(clr_type)
            if flags:
                entry['flags'] = True
        elif kind == 'int':
            entry['range'] = list(_MCP_INT_RANGES[clr_type.FullName])
        # Only scalar values are read: collections, tables, and other complex
        # values can be expensive to build and are summarized by 'display'.
        if kind != 'other':
            try:
                entry['value'] = _mcp_value(getattr(obj, name), kind)
            except Exception as exc:
                entry['value_error'] = _mcp_str(exc)[:300]
        entry['editable'] = bool(
            entry['writable']
            and kind in _MCP_EDITABLE_KINDS
            and not flags
            and not entry.get('read_only_in_details', False)
        )
        properties.append(entry)

    result = {'success': True, 'object': _mcp_summary(obj)}
    try:
        result['object']['parent_id'] = int(obj.Parent.ObjectId)
    except Exception:
        result['object']['parent_id'] = None
    result['object']['api_type'] = str(obj.GetType().FullName)
    try:
        result['unit_system'] = str(ExtAPI.Application.ActiveUnitSystem)
    except Exception:
        result['unit_system'] = None
    result['property_count'] = len(properties)
    result['properties'] = properties
    result['details_without_api'] = gui_only
    if args['include_methods']:
        ignored = ('CreateObjRef', 'GetLifetimeService', 'InitializeLifetimeService',
                   'Equals', 'GetHashCode', 'GetType', 'ToString')
        signatures = set()
        for method in obj.GetType().GetMethods():
            if method.IsSpecialName or not method.IsPublic or method.Name in ignored:
                continue
            parameters = ', '.join([
                _mcp_type_name(p.ParameterType) + ' ' + str(p.Name) for p in method.GetParameters()
            ])
            signatures.add('{0}({1}) -> {2}'.format(
                method.Name, parameters, _mcp_type_name(method.ReturnType)))
        result['methods'] = sorted(signatures)
    result.update(_mcp_context())
    return result
"""

_PROPERTY_CHANGE = r"""

def _mcp_convert(value, clr_type, kind, current):
    # Return (proposed, assignable, error). Types are checked strictly, because
    # the engine would silently coerce, for example, the string "yes" to True.
    if kind == 'bool':
        if not isinstance(value, bool):
            return None, None, 'This property expects true or false.'
        return value, value, None
    if kind == 'int':
        if isinstance(value, bool) or not isinstance(value, _mcp_ints):
            return None, None, 'This property expects an integer.'
        low, high = _MCP_INT_RANGES[clr_type.FullName]
        if value < low or value > high:
            return None, None, 'Value must be between {0} and {1}.'.format(low, high)
        return value, value, None
    if kind == 'float':
        if isinstance(value, bool) or not isinstance(value, _mcp_ints + (float,)):
            return None, None, 'This property expects a number.'
        number = float(value)
        if number != number or number in (float('inf'), float('-inf')):
            return None, None, 'Value must be a finite number.'
        return number, number, None
    if kind == 'string':
        if not isinstance(value, _mcp_text):
            return None, None, 'This property expects a string.'
        return value, value, None
    if kind == 'enum':
        names = list(System.Enum.GetNames(clr_type))
        if _mcp_is_flags(clr_type):
            return None, None, 'Flag enums are not supported. Use run_python_script.'
        if not isinstance(value, _mcp_text) or value not in names:
            return None, None, 'Value must be one of: {0}.'.format(', '.join(names))
        return value, System.Enum.Parse(clr_type, value), None
    if kind == 'quantity':
        if not isinstance(value, _mcp_text):
            return None, None, 'This property expects a quantity string such as "10 [mm]".'
        try:
            quantity = Quantity(value)
        except Exception as exc:
            return None, None, 'Invalid quantity: {0}'.format(_mcp_str(exc))
        if current is None:
            return None, None, (
                'The current value is empty, so the unit cannot be validated. '
                'Use run_python_script.')
        try:
            converted = quantity.ConvertUnit(current.Unit)
        except Exception:
            return None, None, 'Unit [{0}] is not compatible with the current unit [{1}].'.format(
                _mcp_str(quantity.Unit), _mcp_str(current.Unit))
        proposed = {
            'value': _mcp_number(quantity.Value),
            'unit': _mcp_str(quantity.Unit),
            'in_current_unit': {
                'value': _mcp_number(converted.Value), 'unit': _mcp_str(converted.Unit)},
        }
        return proposed, quantity, None
    return None, None, (
        'Properties of type {0} cannot be changed with this tool. '
        'Use run_python_script.'.format(_mcp_type_name(clr_type)))


def _mcp_matches(kind, actual, proposed, assignable):
    if actual is None:
        return False
    if kind == 'quantity':
        try:
            value = float(actual.ConvertUnit(assignable.Unit).Value)
        except Exception:
            return False
        target = float(assignable.Value)
        return abs(value - target) <= 1e-9 * max(1.0, abs(target))
    if kind == 'float':
        return abs(float(actual) - proposed) <= 1e-12 * max(1.0, abs(proposed))
    return _mcp_value(actual, kind) == proposed


def _mcp_prepare_change(args):
    obj = DataModel.GetObjectById(args['object_id'])
    if obj is None:
        return None, _mcp_error('not_found', 'No object has ID {0}.'.format(args['object_id']))
    name = args['property_name']
    reflected = _mcp_properties(obj)
    info = reflected.get(name)
    if info is None:
        return None, _mcp_error(
            'invalid_arguments',
            'Object {0} has no API property {1}.'.format(args['object_id'], name),
            {'candidates': sorted(reflected)},
        )
    clr_type, kind, nullable = _mcp_kind(info.PropertyType)
    target = _mcp_summary(obj)
    target['property'] = name
    target['type'] = _mcp_type_name(clr_type)
    errors = []
    warnings = []
    read_only_in_details = False
    hidden_in_details = False
    try:
        detail = obj.PropertyByAPIName(name)
        if detail is not None:
            target['caption'] = _mcp_str(detail.Caption)
            read_only_in_details = bool(detail.ReadOnly)
            hidden_in_details = not bool(detail.Visible)
    except Exception:
        pass
    if not _mcp_writable(info):
        errors.append('{0} is read-only in the Mechanical API.'.format(name))
    elif read_only_in_details:
        errors.append(
            '{0} is read-only in the Details view for the current object state.'.format(name))
    elif hidden_in_details:
        warnings.append(
            '{0} is hidden in the Details view for the current object state, so Mechanical '
            'may not use the value.'.format(name))
    try:
        current_raw = getattr(obj, name)
    except Exception as exc:
        return None, _mcp_error(
            'upstream_error', 'Cannot read the current value: {0}'.format(_mcp_str(exc)))
    current = _mcp_value(current_raw, kind)
    proposed, assignable, problem = _mcp_convert(args['value'], clr_type, kind, current_raw)
    if problem:
        errors.append(problem)
    plan = {
        'obj': obj,
        'kind': kind,
        'current_raw': current_raw,
        'assignable': assignable,
        'target': target,
        'current': current,
        'proposed': proposed,
        'errors': errors,
        'warnings': warnings,
        'fingerprint': json.dumps([kind, current], sort_keys=True, ensure_ascii=False),
    }
    return plan, None


def _mcp_preview_change(args):
    plan, error = _mcp_prepare_change(args)
    if error is not None:
        return error
    valid = not plan['errors']
    result = {
        'success': True,
        'target': plan['target'],
        'current_value': plan['current'],
        'proposed_value': plan['proposed'],
        'validation': {'valid': valid, 'errors': plan['errors'], 'warnings': plan['warnings']},
        'fingerprint': plan['fingerprint'],
    }
    if valid:
        result['no_change'] = _mcp_matches(
            plan['kind'], plan['current_raw'], plan['proposed'], plan['assignable'])
    result.update(_mcp_context())
    return result


def _mcp_apply_change(args):
    plan, error = _mcp_prepare_change(args)
    if error is not None:
        return error
    if plan['errors']:
        return _mcp_error('validation_failed', ' '.join(plan['errors']),
                          {'current_value': plan['current']})
    if plan['fingerprint'] != args['fingerprint']:
        return _mcp_error(
            'stale_preview',
            'The current value changed after the preview. Preview the change again.',
            {'current_value': plan['current']},
        )
    try:
        setattr(plan['obj'], args['property_name'], plan['assignable'])
    except Exception as exc:
        return _mcp_error(
            'upstream_error', 'Mechanical rejected the value: {0}'.format(_mcp_str(exc)),
            {'current_value': plan['current']})
    try:
        after_raw = getattr(plan['obj'], args['property_name'])
        after = _mcp_value(after_raw, plan['kind'])
        matches = _mcp_matches(plan['kind'], after_raw, plan['proposed'], plan['assignable'])
    except Exception as exc:
        after = None
        matches = False
        plan['warnings'].append('Cannot read the value back: {0}'.format(_mcp_str(exc)))
    result = {
        'success': True,
        'target': plan['target'],
        'previous_value': plan['current'],
        'value': after,
        'readback_matches': matches,
        'warnings': plan['warnings'],
    }
    if not matches:
        result['warnings'].append(
            'Mechanical stored a different value than requested. Check the value above.')
    result.update(_mcp_context())
    return result
"""

_CHECK_SCRIPT = r"""

def _mcp_check_script(args):
    result = {'success': True}
    try:
        compile(args['source'], '<mcp-check>', 'exec')
        result['engine_syntax'] = {'valid': True}
    except SyntaxError as exc:
        result['engine_syntax'] = {
            'valid': False,
            'message': _mcp_str(exc.msg),
            'line': exc.lineno,
            'column': exc.offset,
            'text': (exc.text or '').rstrip(),
        }
    space = globals()
    builtins_obj = space.get('__builtins__')
    if isinstance(builtins_obj, dict):
        builtins_names = set(builtins_obj)
        read_builtin = builtins_obj.get
    else:
        builtins_names = set(dir(builtins_obj))
        read_builtin = lambda name: getattr(builtins_obj, name)
    resolutions = []
    for parts in args['chains']:
        root = parts[0]
        if root in space:
            obj = space[root]
        elif root in builtins_names:
            obj = read_builtin(root)
        else:
            resolutions.append({'status': 'undefined', 'index': 0})
            continue
        entry = {'status': 'ok'}
        for index in range(1, len(parts)):
            attribute = parts[index]
            try:
                members = dir(obj)
            except Exception:
                entry = {'status': 'unverified', 'index': index, 'reason': 'members unavailable'}
                break
            # hasattr only runs for names that dir() does not list, so it only
            # confirms dynamic attributes and never reads a listed property.
            if attribute not in members and not hasattr(obj, attribute):
                candidates = [m for m in members if not str(m).startswith('_')][:2000]
                entry = {'status': 'missing', 'index': index, 'candidates': candidates}
                break
            if index == len(parts) - 1:
                break
            # Properties are read to continue the chain. Methods are never called.
            try:
                obj = getattr(obj, attribute)
            except Exception as exc:
                entry = {'status': 'unverified', 'index': index, 'reason': _mcp_str(exc)[:200]}
                break
            if obj is None:
                entry = {'status': 'unverified', 'index': index, 'reason': 'value is None'}
                break
        resolutions.append(entry)
    result['resolutions'] = resolutions
    result.update(_mcp_context())
    return result
"""

_API_DOCUMENTATION = r"""
import re

def _mcp_doc_content(node):
    parts = []
    for child in node.ChildNodes:
        if int(child.NodeType) in (3, 4, 13, 14):
            parts.append(_mcp_str(child.Value))
        elif child.Name in ('see', 'seealso'):
            text = _mcp_doc_content(child)
            reference = child.GetAttribute('cref')
            if len(reference) > 1 and reference[1] == ':':
                reference = reference[2:]
            parts.append(text or reference or child.GetAttribute('langword')
                         or child.GetAttribute('href'))
        elif child.Name in ('paramref', 'typeparamref'):
            parts.append(child.GetAttribute('name'))
        else:
            text = _mcp_doc_content(child)
            if child.Name in ('para', 'code', 'br', 'item'):
                text = '\n' + text + '\n'
            parts.append(text)
    return ''.join(parts)

def _mcp_doc_text(node, tag, budget):
    child = node.SelectSingleNode(tag)
    text = _mcp_doc_content(child).strip() if child is not None else ''
    if tag != 'example':
        text = ' '.join(text.split())
    return text[:budget], len(text) > budget


def _mcp_useful_summary(text):
    return bool(text and not re.match(r'^(Gets or sets|Gets|Sets) the [\w.]+\.?$', text))


def _mcp_xml_parameter(clr_type):
    if clr_type.IsByRef:
        return _mcp_xml_parameter(clr_type.GetElementType()) + '@'
    if clr_type.IsArray:
        rank = clr_type.GetArrayRank()
        suffix = '[]' if rank == 1 else '[' + ','.join(['0:'] * rank) + ']'
        return _mcp_xml_parameter(clr_type.GetElementType()) + suffix
    if clr_type.IsGenericParameter:
        prefix = '``' if clr_type.DeclaringMethod is not None else '`'
        return prefix + str(clr_type.GenericParameterPosition)
    if clr_type.IsGenericType:
        base = clr_type.GetGenericTypeDefinition().FullName.split('`')[0]
        return base.replace('+', '.') + '{' + ','.join([
            _mcp_xml_parameter(arg) for arg in clr_type.GetGenericArguments()]) + '}'
    return (clr_type.FullName or clr_type.Name).replace('+', '.')


def _mcp_xml_index(assembly):
    path = System.IO.Path.ChangeExtension(assembly.Location, '.xml')
    stamp = System.IO.File.GetLastWriteTimeUtc(path).Ticks
    cache = globals().setdefault('_mcp_doc_cache', {})
    key = (path, stamp)
    if key in cache:
        return cache[key]
    result = {'source': path, 'status': 'missing', 'members': {}}
    try:
        if System.IO.File.Exists(path):
            clr.AddReference('System.Xml')
            from System.Xml import XmlDocument, XmlReader, XmlReaderSettings, DtdProcessing
            settings = XmlReaderSettings()
            settings.DtdProcessing = DtdProcessing.Prohibit
            settings.XmlResolver = None
            reader = XmlReader.Create(path, settings)
            try:
                doc = XmlDocument()
                doc.XmlResolver = None
                doc.Load(reader)
            finally:
                reader.Dispose()
            result['members'] = dict((node.GetAttribute('name'), node)
                                     for node in doc.SelectNodes('/doc/members/member'))
            result['status'] = 'available'
    except Exception:
        result['status'] = 'unavailable'
    if len(cache) >= 16:
        cache.clear()
    cache[key] = result
    return result


def _mcp_documentation(clr_type, member=None, kind=None, info=None, full=False):
    try:
        owners = []
        if member is None:
            owners.append((clr_type, 'T:' + clr_type.FullName.replace('+', '.')))
        elif kind == 'method':
            for method in clr_type.GetMethods():
                if method.Name != member:
                    continue
                owner = method.DeclaringType
                name = 'M:' + owner.FullName.replace('+', '.') + '.' + method.Name
                parameters = list(method.GetParameters())
                if parameters:
                    name += '(' + ','.join([_mcp_xml_parameter(p.ParameterType)
                                             for p in parameters]) + ')'
                owners.append((owner, name))
        else:
            reflected = info if info is not None else clr_type.GetField(member)
            owner = reflected.DeclaringType if reflected is not None else clr_type
            prefix = 'P:' if kind == 'property' else 'F:'
            owners.append((owner, prefix + owner.FullName.replace('+', '.') + '.' + member))
        entries = []
        source = None
        status = 'missing'
        seen = set()
        for owner, name in owners:
            if name in seen:
                continue
            seen.add(name)
            index = _mcp_xml_index(owner.Assembly)
            source, status = index['source'], index['status']
            node = index['members'].get(name)
            if node is None:
                continue
            complete_summary, _ = _mcp_doc_text(node, 'summary', 16000)
            summary, summary_cut = _mcp_doc_text(node, 'summary', 2000 if full else 240)
            if not _mcp_useful_summary(complete_summary):
                summary = ''
            entry = {'member_id': name}
            if summary:
                entry['summary'] = summary
            if full:
                cut = ['summary'] if summary_cut else []
                for tag, budget in (('remarks', 3000), ('returns', 1500), ('example', 4000)):
                    text, truncated = _mcp_doc_text(node, tag, budget)
                    if text:
                        entry[tag] = text
                    if truncated:
                        cut.append(tag)
                parameters = []
                for param in node.SelectNodes('param'):
                    text = ' '.join(_mcp_doc_content(param).split())
                    parameters.append({
                        'name': param.GetAttribute('name'), 'description': text[:1000]})
                    if len(text) > 1000:
                        cut.append('parameters')
                if parameters:
                    entry['parameters'] = parameters[:20]
                    if len(parameters) > 20:
                        cut.append('parameters')
                if cut:
                    entry['truncated_fields'] = sorted(set(cut))
            if len(entry) > 1:
                entries.append(entry)
            if len(entries) >= (3 if full else 1):
                break
        if entries:
            status = 'available'
        elif status == 'available':
            status = 'no_descriptive_text'
        return {
            'status': status,
            'source': source, 'source_kind': 'installed_xml', 'entries': entries,
        }
    except Exception:
        return {'status': 'unavailable', 'source_kind': 'installed_xml', 'entries': []}
"""

_SEARCH_API = r"""
import re

_MCP_API_NAMESPACES = ('Ansys.ACT.Automation.Mechanical', 'Ansys.Mechanical.DataModel.Enums')
_MCP_KIND_ORDER = {'property': 0, 'method': 1, 'enum_value': 2}
_MCP_TRAIL_CALL = re.compile(r'\s*\(\s*\)\s*$')
_MCP_SPLIT_QUERY = re.compile(r'[\s._/\-()\[\],:;]+')
_MCP_SPLIT_IDENT = re.compile(r'[A-Z]+(?=[A-Z][a-z]|\d|[^A-Za-z]|$)|[A-Z]?[a-z]+|\d+')
_MCP_KEEP_TRAILING_S = frozenset((
    'alias', 'bias', 'graphics', 'mises', 'series', 'species', 'vonmises',
))
_MCP_IRREGULAR_SINGULARS = {
    'analyses': 'analysis',
    'axes': 'axis',
    'indices': 'index',
    'statuses': 'status',
}
_MCP_ADD_TOKEN = frozenset(('add',))
# Applied sequentially; keep longer phrases before sub-phrases.
_MCP_PHRASE_ALIASES = (
    (('von', 'mises'), ('equivalent',)),
    (('vonmises',), ('equivalent',)),
    (('save', 'image'), ('export', 'image')),
    (('save', 'screenshot'), ('export', 'image')),
    (('screenshot',), ('export', 'image')),
)


def _mcp_singular(word):
    if word in _MCP_IRREGULAR_SINGULARS:
        return _MCP_IRREGULAR_SINGULARS[word]
    if len(word) <= 3 or word in _MCP_KEEP_TRAILING_S:
        return word
    if word.endswith('ies') and len(word) > 4:
        return word[:-3] + 'y'
    if word.endswith(('sses', 'shes', 'ches', 'xes', 'zzes')) and len(word) > 4:
        return word[:-2]
    if word.endswith('s') and not word.endswith(('ss', 'us', 'is', 'ys')):
        return word[:-1]
    return word


def _mcp_ident_tokens(text):
    return tuple(_mcp_singular(tok.lower()) for tok in _MCP_SPLIT_IDENT.findall(text))


def _mcp_query_variants(raw_words):
    variants = []
    seen = set()

    def _add(words, is_alias):
        deduped = []
        for word in words:
            if word and word not in deduped:
                deduped.append(word)
        if not deduped:
            return
        key = tuple(deduped)
        if key not in seen:
            seen.add(key)
            variants.append((key, frozenset(deduped), is_alias))

    norm = [_mcp_singular(w) for w in raw_words]
    _add(norm, False)
    if any(n not in r for r, n in zip(raw_words, norm)):
        _add(raw_words, False)

    expanded = list(norm)
    changed = False
    for source, target in _MCP_PHRASE_ALIASES:
        span = len(source)
        out = []
        pos = 0
        while pos < len(expanded):
            if tuple(expanded[pos : pos + span]) == source:
                out.extend(target)
                pos += span
                changed = True
            else:
                out.append(expanded[pos])
                pos += 1
        expanded = out
    if changed:
        _add(expanded, True)
    return variants


def _mcp_api_index():
    # Reflecting over every automation type takes about 2 s, so build once per session.
    cached = globals().get('_mcp_api_cache')
    if cached is not None:
        return cached
    types = []
    assemblies = set()
    seeds = (Ansys.ACT.Automation.Mechanical.Model, Ansys.Mechanical.DataModel.Enums.SolverType)
    for seed in seeds:
        assembly = clr.GetClrType(seed).Assembly
        if assembly.FullName in assemblies:
            continue
        assemblies.add(assembly.FullName)
        for clr_type in assembly.GetExportedTypes():
            namespace = clr_type.Namespace or ''
            if namespace.startswith(_MCP_API_NAMESPACES):
                types.append(clr_type)
    # Entry points live outside those namespaces; index them under their script names.
    aliases = {}
    for alias, read in (
        ('ExtAPI', lambda: ExtAPI),
        ('DataModel', lambda: DataModel),
        ('Graphics', lambda: Graphics),
        ('Graphics.Camera', lambda: Graphics.Camera),
        ('ExtAPI.Application', lambda: ExtAPI.Application),
        ('ExtAPI.SelectionManager', lambda: ExtAPI.SelectionManager),
        ('Quantity', lambda: Quantity('1 [m]')),
    ):
        try:
            clr_type = read().GetType()
        except Exception:
            continue
        aliases[clr_type.FullName] = alias
        if clr_type not in types:
            types.append(clr_type)
    entries = []
    for clr_type in types:
        display = aliases.get(clr_type.FullName, clr_type.Name)
        prefix = display.lower() + '.'
        if clr_type.IsEnum:
            for name in System.Enum.GetNames(clr_type):
                entries.append((prefix + name.lower(), clr_type, name, 'enum_value', None))
            continue
        names = set()
        for info in clr_type.GetProperties():
            if info.Name in names or info.Name == 'InternalObject':
                continue
            names.add(info.Name)
            entries.append((prefix + info.Name.lower(), clr_type, info.Name, 'property', info))
        for method in clr_type.GetMethods():
            if method.IsSpecialName or method.Name in names:
                continue
            if not (method.DeclaringType.Namespace or '').startswith('Ansys'):
                continue
            names.add(method.Name)
            entries.append((prefix + method.Name.lower(), clr_type, method.Name, 'method', None))
    cached = {'types': types, 'entries': entries, 'aliases': aliases}
    globals()['_mcp_api_cache'] = cached
    return cached


def _mcp_signature(clr_type, member, kind, info):
    if kind == 'property':
        access = 'read/write' if _mcp_writable(info) else 'read-only'
        return '{0}: {1} ({2})'.format(member, _mcp_type_name(info.PropertyType), access)
    if kind == 'method':
        overloads = []
        for method in clr_type.GetMethods():
            if method.Name != member:
                continue
            parameters = ', '.join([
                _mcp_type_name(p.ParameterType) + ' ' + str(p.Name)
                for p in method.GetParameters()])
            overloads.append('{0}({1}) -> {2}'.format(
                member, parameters, _mcp_type_name(method.ReturnType)))
        return ' | '.join(sorted(set(overloads))[:3])
    return '{0}.{1}'.format(clr_type.Name, member)


def _mcp_search_api(args):
    raw_exact = _MCP_TRAIL_CALL.sub('', args['query'].strip().lower())
    raw_words = [w for w in _MCP_SPLIT_QUERY.split(raw_exact) if w]
    if not raw_words:
        return _mcp_error('invalid_arguments', 'query must contain a word to search for.')
    joined = ''.join(raw_words)
    has_dot = '.' in raw_exact
    if has_dot:
        dot_raw_exact = '.' + raw_exact
        exact_member = raw_exact.rsplit('.', 1)[-1]
        dotted_exact = ''
        dotted_member = ''
    else:
        dot_raw_exact = ''
        exact_member = ''
        space_parts = raw_exact.split()
        if len(space_parts) > 1:
            dotted_exact = '.'.join(space_parts)
            dotted_member = space_parts[-1]
        else:
            dotted_exact = ''
            dotted_member = ''
    variants = _mcp_query_variants(raw_words)
    limit = args['limit']
    index = _mcp_api_index()

    # A query that names a type returns its full member list, like help() on a class.
    aliases = index['aliases']
    variant_joined = set(''.join(words) for words, _, _ in variants)
    variant_joined.add(joined)
    exact_types = []
    fallback_types = []
    for clr_type in index['types']:
        full_low = (clr_type.FullName or '').lower()
        alias_low = aliases.get(clr_type.FullName, '').lower()
        name_low = clr_type.Name.lower()
        if raw_exact in (name_low, full_low, alias_low):
            exact_types.append(clr_type)
        elif not has_dot:
            compact_names = (
                name_low,
                full_low.replace('.', ''),
                alias_low.replace('.', ''),
            )
            if any(vj in compact_names for vj in variant_joined):
                fallback_types.append(clr_type)
    described = []
    for clr_type in (exact_types + fallback_types)[:3]:
        members = [
            _mcp_signature(t, member, kind, info)
            for _, t, member, kind, info in index['entries'] if t is clr_type
        ]
        described.append({
            'type': str(clr_type.FullName),
            'script_name': aliases.get(clr_type.FullName),
            'kind': 'enum' if clr_type.IsEnum else 'class',
            'members': members,
            'documentation': _mcp_documentation(clr_type, full=True),
        })

    # Built once per session; reuse member and type token sets to keep cold start light.
    search_meta = index.get('search_meta')
    if search_meta is None:
        type_full = dict((t, (t.FullName or '').lower()) for t in index['types'])
        type_tokens = dict(
            (t, frozenset(_mcp_ident_tokens(aliases.get(t.FullName, t.Name))))
            for t in index['types']
        )
        member_cache = {}
        search_meta = []
        for key, clr_type, member, _, _ in index['entries']:
            cached_m = member_cache.get(member)
            if cached_m is None:
                m_tokens = _mcp_ident_tokens(member)
                cached_m = (
                    member.lower(),
                    frozenset(m_tokens),
                    bool(m_tokens and m_tokens[0] == 'add'),
                )
                member_cache[member] = cached_m
            mlow, m_set, starts_add = cached_m
            qualified = type_full[clr_type] + '.' + mlow
            alias_key = None if key in qualified else key
            search_meta.append((
                qualified,
                alias_key,
                mlow,
                m_set,
                type_tokens[clr_type],
                starts_add,
            ))
        index['search_meta'] = search_meta

    ranked = []
    for pos, (key, clr_type, member, kind, info) in enumerate(index['entries']):
        qualified, alias_key, mlow, m_set, t_tokens, starts_add = search_meta[pos]
        best = None

        # Sort keys are 7-tuples bucketed by leading tier (0..5); secondary slots
        # are tier-specific so each tier orders candidates by its own tie-breakers.
        # Tier 0: Exact qualified names preserving dot and underscore boundaries.
        if has_dot and mlow == exact_member and (
            key == raw_exact
            or qualified == raw_exact
            or qualified.endswith(dot_raw_exact)
            or key.endswith(dot_raw_exact)
        ):
            best = (0, 0, 0, 0, len(key), _MCP_KIND_ORDER[kind], key)
        elif (not has_dot and mlow == raw_exact) or (
            dotted_exact
            and mlow == dotted_member
            and (key == dotted_exact or qualified == dotted_exact)
        ):
            # Tier 1a: Exact raw member identifier (or space-separated Type Member)
            # takes precedence over pluralized or Add<Target> matches.
            best = (1, 0, _MCP_KIND_ORDER[kind], 0, len(key), 0, key)
        else:
            for words, wset, is_alias in variants:
                tok_in_km = True
                for word in words:
                    if word not in m_set and word not in t_tokens:
                        tok_in_km = False
                        break
                if not tok_in_km:
                    in_qual = True
                    for word in words:
                        if word not in qualified:
                            in_qual = False
                            break
                    if not in_qual:
                        if not alias_key:
                            continue
                        in_alias = True
                        for word in words:
                            if word not in alias_key:
                                in_alias = False
                                break
                        if not in_alias:
                            continue

                kind_ord = _MCP_KIND_ORDER[kind]
                is_enum = 1 if kind == 'enum_value' else 0
                alias_ord = 1 if is_alias else 0
                is_add_creator = (
                    kind == 'method'
                    and starts_add
                    and 'add' not in wset
                    and m_set == (wset | _MCP_ADD_TOKEN)
                )
                if (not is_alias and mlow == joined) or wset == m_set or is_add_creator:
                    # Tier 1b: Normalized/multi-word exact member or Add<Target> creator;
                    # kind_ord precedes alias_ord so actionable properties/methods outrank
                    # enum values on UI phrases such as "von mises stress".
                    sub_ord = (
                        0 if (not is_alias and mlow == joined) else (1 if wset == m_set else 2)
                    )
                    cand = (1, 1, kind_ord, sub_ord, alias_ord, len(key), key)
                elif tok_in_km and (wset & m_set):
                    # Tier 2: Whole-token match across DisplayType.Member with >=1 word in member.
                    extra = (len(m_set) if wset <= m_set else len(m_set | t_tokens)) - len(wset)
                    cand = (2, is_enum, extra, alias_ord, len(key), kind_ord, key)
                elif all(w in mlow for w in words):
                    # Tier 3: Substring match of all query words inside member name.
                    cand = (3, is_enum, len(m_set), alias_ord, len(key), kind_ord, key)
                elif any(w in mlow for w in words):
                    # Tier 4: Substring match with >=1 word in member name.
                    cand = (4, is_enum, len(m_set | t_tokens), alias_ord, len(key), kind_ord, key)
                else:
                    # Tier 5: Fallback matches relying on namespace or type name only.
                    cand = (5, is_enum, len(m_set | t_tokens), alias_ord, len(key), kind_ord, key)

                if best is None or cand < best:
                    best = cand

        if best is not None:
            ranked.append((best, clr_type, member, kind, info))

    ranked.sort(key=lambda r: r[0])
    matches = []
    for score, clr_type, member, kind, info in ranked[:limit]:
        exact = score[0] == 0
        documentation = _mcp_documentation(clr_type, member, kind, info, full=exact)
        match = {
            'name': '{0}.{1}'.format(aliases.get(clr_type.FullName, clr_type.Name), member),
            'type': str(clr_type.FullName),
            'kind': kind,
            'signature': _mcp_signature(clr_type, member, kind, info),
        }
        if exact:
            match['documentation'] = documentation
        elif documentation['entries']:
            match['summary'] = documentation['entries'][0].get('summary', '')
        matches.append(match)
    result = {
        'success': True,
        'query': args['query'],
        'match_count': len(ranked),
        'truncated': len(ranked) > len(matches),
        'types': described,
        'matches': matches,
        'documentation_source': 'Installed XML beside reflected assemblies; no network requests.',
    }
    result.update(_mcp_context())
    return result
"""


def _encode(args: dict[str, Any]) -> str:
    """Encode tool arguments as base64 JSON, which is safe to embed in a script."""
    return base64.b64encode(json.dumps(args).encode("utf-8")).decode("ascii")


def _build(body: str, entry_point: str, args: dict[str, Any]) -> str:
    call = f'{entry_point}(_mcp_payload("{_encode(args)}"))'
    return f"{_HELPERS}{body}\njson.dumps({call}, ensure_ascii=False)\n"


def find_objects_script(args: dict[str, Any]) -> str:
    """Return the Mechanical script that searches the Outline tree."""
    return _build(_FIND_OBJECTS, "_mcp_find_objects", args)


def describe_object_script(args: dict[str, Any]) -> str:
    """Return the Mechanical script that describes one object."""
    return _build(_DESCRIBE_OBJECT, "_mcp_describe_object", args)


def search_api_script(args: dict[str, Any]) -> str:
    """Return the Mechanical script that searches the API of the connected release."""
    return _build(_API_DOCUMENTATION + _SEARCH_API, "_mcp_search_api", args)


def preview_change_script(args: dict[str, Any]) -> str:
    """Return the Mechanical script that validates a property change without applying it."""
    return _build(_PROPERTY_CHANGE, "_mcp_preview_change", args)


def apply_change_script(args: dict[str, Any]) -> str:
    """Return the Mechanical script that applies a previewed property change."""
    return _build(_PROPERTY_CHANGE, "_mcp_apply_change", args)


def check_script_script(args: dict[str, Any]) -> str:
    """Return the Mechanical script that compiles a script and resolves its API names."""
    return _build(_CHECK_SCRIPT, "_mcp_check_script", args)


def close_matches(word: str, candidates: list[str], limit: int = 3) -> list[str]:
    """Return the candidates closest to ``word``, preferring a case-insensitive match."""
    names = [str(c) for c in candidates]
    exact = [c for c in names if c.lower() == word.lower()]
    similar = difflib.get_close_matches(word, names, n=limit, cutoff=0.6)
    return list(dict.fromkeys(exact + similar))[:limit]


def extract_api_chains(script: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None, bool]:
    """Collect attribute chains rooted in names the script does not define itself.

    Parameters
    ----------
    script : str
        Script source.

    Returns
    -------
    tuple
        ``(chains, syntax_error, has_star_import)``. Each chain holds ``parts``
        (for example ``["Model", "Mesh", "ElementSize"]``), ``line``, and
        ``column``. ``syntax_error`` is set when the script is not valid Python 3,
        in which case no chains are returned.
    """
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        return [], {"message": exc.msg, "line": exc.lineno, "column": exc.offset}, False

    bound: set[str] = set()
    star_import = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    star_import = True
                else:
                    bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)

    # Only the outermost node of each ``a.b.c`` chain starts a chain.
    inner = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, (ast.Attribute, ast.Name))
    }
    chains: dict[tuple[str, ...], dict[str, Any]] = {}
    for node in ast.walk(tree):
        if id(node) in inner or not isinstance(node, (ast.Attribute, ast.Name)):
            continue
        parts: list[str] = []
        current: ast.AST = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if not isinstance(current, ast.Name):
            continue
        if current.id in bound or current.id in _STATEMENT_NAMES:
            continue
        key = (current.id, *reversed(parts))
        if key not in chains:
            chains[key] = {"parts": list(key), "line": node.lineno, "column": node.col_offset + 1}
    ordered = sorted(chains.values(), key=lambda c: (c["line"], c["column"]))
    return ordered, None, star_import


def store_preview(
    store: dict[str, dict[str, Any]],
    mechanical: Any,
    object_id: int,
    property_name: str,
    value: Any,
    fingerprint: str,
) -> str:
    """Record a valid preview and return its single-use token."""
    now = time.monotonic()
    for token in [t for t, e in store.items() if now - e["issued"] > PREVIEW_TTL_SECONDS]:
        store.pop(token, None)
    while len(store) >= MAX_PENDING_PREVIEWS:
        store.pop(next(iter(store)))
    token = secrets.token_urlsafe(16)
    store[token] = {
        # The object, not id(): ids are reused after a session is freed.
        "session": mechanical,
        "object_id": object_id,
        "property_name": property_name,
        "value": json.dumps(value),
        "fingerprint": fingerprint,
        "issued": now,
    }
    return token


def take_preview(
    store: dict[str, dict[str, Any]],
    token: str,
    mechanical: Any,
    object_id: int,
    property_name: str,
    value: Any,
) -> dict[str, Any]:
    """Consume a preview token, checking that it matches this session and change.

    Raises
    ------
    StalePreviewError
        If the token is unknown, already used, expired, or from another session.
    InvalidArgumentsError
        If the token was issued for a different object, property, or value.
    """
    entry = store.pop(token, None)
    if entry is None:
        raise StalePreviewError(
            "Unknown or already used preview token. Call preview_property_change again."
        )
    if time.monotonic() - entry["issued"] > PREVIEW_TTL_SECONDS:
        raise StalePreviewError("The preview expired. Call preview_property_change again.")
    if entry["session"] is not mechanical:
        raise StalePreviewError(
            "The preview was made for a different Mechanical session. "
            "Call preview_property_change again."
        )
    if (entry["object_id"], entry["property_name"], entry["value"]) != (
        object_id,
        property_name,
        json.dumps(value),
    ):
        raise InvalidArgumentsError(
            "The preview token was issued for a different object, property, or value. "
            "Pass the same arguments that were previewed."
        )
    return entry
