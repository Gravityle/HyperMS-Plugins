"""115 peer file, peer move (OSS/sample upload + safe overwrite), and resource action adapters."""
from __future__ import annotations

import base64
from datetime import datetime
from email.utils import formatdate
import hashlib
import hmac
import json
import re
import secrets
from time import time
from urllib.parse import quote, urlsplit
from uuid import uuid4
import xml.etree.ElementTree as ET

from .client import (
    _error as _p115_error,
    _identifier as _p115_identifier,
    _name as _p115_name,
    _request_bytes as _p115_request_bytes,
)
from .file_protocol import USER_AGENT as _FILE_USER_AGENT
from .gateway import P115GatewayAdapter
from .offline import P115OfflineAdapter
from .organize import P115OrganizeAdapter

_OSS_PART_SIZE = 10 * 1024 * 1024
_IN_MEMORY_BUF_LIMIT = 64 * 1024 * 1024
_MAX_RANGE_SIGN_BYTES = 8 * 1024 * 1024
_UPLOAD_STS_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) 115disk/30.1.0'
_OSS_BUCKET_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,62}$')
_RANGE_RE = re.compile(r'(\d{1,20})-(\d{1,20})')


def _validate_source_url(resource):
    url = str((resource or {}).get('url') or '')
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise _p115_error()
    return url, dict((resource or {}).get('headers') or {})


def _validate_oss_target(bucket, object_key):
    if not isinstance(bucket, str) or not _OSS_BUCKET_RE.fullmatch(bucket):
        return False
    if (
        not isinstance(object_key, str)
        or not object_key
        or len(object_key) > 1024
        or object_key.startswith('/')
        or '\\' in object_key
        or any(ord(c) < 32 or ord(c) == 127 for c in object_key)
        or any(part == '..' for part in object_key.split('/'))
    ):
        return False
    return True


def _has_oss_target(reply):
    return isinstance(reply, dict) and _validate_oss_target(reply.get('bucket'), reply.get('object'))


def _extract_oss_callback_headers(callback):
    headers = {}
    parsed = callback
    if isinstance(callback, str):
        raw = callback.strip()
        if not raw:
            return headers
        if raw.startswith('{'):
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw
        else:
            if '\r' in raw or '\n' in raw:
                raise _p115_error('上传回调头无效')
            return {'x-oss-callback': raw}
    if isinstance(parsed, dict):
        cb = parsed.get('callback')
        cb_var = parsed.get('callback_var')
        if isinstance(cb, str) and cb.strip():
            if '\r' in cb or '\n' in cb:
                raise _p115_error('上传回调头无效')
            headers['x-oss-callback'] = cb.strip()
        if isinstance(cb_var, str) and cb_var.strip():
            if '\r' in cb_var or '\n' in cb_var:
                raise _p115_error('上传回调头无效')
            headers['x-oss-callback-var'] = cb_var.strip()
    return headers


def _build_oss_v1_headers(
    *,
    method,
    bucket,
    object_key,
    access_key_id,
    access_key_secret,
    security_token,
    content_type='',
    content_md5='',
    subresource='',
    extra_headers=None,
    date_str=None,
):
    date_val = date_str or formatdate(usegmt=True)
    oss_headers = {'x-oss-security-token': security_token}
    headers = {'Date': date_val}
    if content_type:
        headers['Content-Type'] = content_type
    if content_md5:
        headers['Content-MD5'] = content_md5
    for key, value in (extra_headers or {}).items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        cleaned = value.strip()
        if '\r' in key or '\n' in key or '\r' in cleaned or '\n' in cleaned:
            raise _p115_error('上传请求头无效')
        if key.lower().startswith('x-oss-'):
            oss_headers[key.lower()] = cleaned
        else:
            headers[key] = cleaned
    for key, value in oss_headers.items():
        headers[key] = value
    canon_oss = ''.join(f'{key}:{oss_headers[key]}\n' for key in sorted(oss_headers))
    canon_resource = f'/{bucket}/{object_key}' + (f'?{subresource}' if subresource else '')
    string_to_sign = '\n'.join([method.upper(), content_md5, content_type, date_val, canon_oss + canon_resource])
    signature = base64.b64encode(
        hmac.new(access_key_secret.encode('utf-8'), string_to_sign.encode('utf-8'), hashlib.sha1).digest()
    ).decode('ascii')
    headers['Authorization'] = f'OSS {access_key_id}:{signature}'
    return headers


def _parse_oss_upload_id(xml_bytes):
    if b'<!DOCTYPE' in xml_bytes.upper() or b'<!ENTITY' in xml_bytes.upper():
        raise _p115_error('分片上传初始化响应无效')
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise _p115_error('分片上传初始化响应无效') from None
    for elem in root.iter():
        tag = elem.tag.rsplit('}', 1)[-1] if isinstance(elem.tag, str) else ''
        if tag == 'UploadId' and elem.text and elem.text.strip():
            return elem.text.strip()
    raise _p115_error('分片上传初始化响应缺少 UploadId')


def _parse_oss_receipt(body, *, has_callback):
    if not body:
        if has_callback:
            raise _p115_error('上传回执为空')
        return {}
    try:
        receipt = json.loads(body)
    except ValueError:
        if has_callback:
            raise _p115_error('上传回执未确认') from None
        return {}
    if isinstance(receipt, dict) and has_callback and 'state' in receipt and receipt.get('state') not in (True, 1):
        raise _p115_error('上传回执未确认')
    return receipt if isinstance(receipt, dict) else {}


class P115PeerMoveAdapter(P115GatewayAdapter):
    """Verified snapshot import, including pure in-memory OSS and fallback uploads."""

    async def ensure_folder(self, *, parent_id, name, checkpoint):
        checkpoint()
        parent_id = _p115_identifier(parent_id or '0')
        adapter = P115OrganizeAdapter(self._cookie, client=self._client)
        existing = await adapter._find_existing_folder_cid(parent_id, name)
        if existing is not None:
            return existing, False
        result = await adapter._create_folder_detail(parent_id, name)
        checkpoint()
        return result

    async def list_existing_files(self, *, parent_id, checkpoint):
        checkpoint()
        parent_id = _p115_identifier(parent_id or '0')
        rows = await self.browse(parent_id)
        file_meta = getattr(self, 'file_meta', None) or {}
        existing = {}
        for row in rows:
            if row.get('is_dir'):
                continue
            name = row.get('name')
            if not isinstance(name, str) or not name:
                continue
            meta = file_meta.get(row.get('file_id')) or {}
            existing[name] = {**row, **meta}
        return existing

    @staticmethod
    def _next_conflict_name(name, existing):
        if name not in existing:
            return name
        dot = name.rfind('.')
        stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, '')
        counter = 1
        while True:
            candidate = f'{stem} ({counter}){ext}'
            if candidate not in existing:
                return candidate
            counter += 1

    @staticmethod
    def _temp_overwrite_name(name, existing):
        dot = name.rfind('.')
        stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, '')
        while True:
            tag = f'.hms-{secrets.token_hex(4)}'
            if len(tag) + len(ext) < 240:
                candidate = f'{stem[:240 - len(tag) - len(ext)]}{tag}{ext}'
            else:
                candidate = f'hms-tmp-{secrets.token_hex(8)}'
            if candidate != name and candidate not in existing:
                return candidate

    @staticmethod
    def _backup_overwrite_name(name, existing, *, exclude=()):
        dot = name.rfind('.')
        stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, '')
        reserved = {name, *exclude}
        while True:
            tag = f'.hms-bak-{uuid4().hex[:8]}'
            if len(tag) + len(ext) < 240:
                candidate = f'{stem[:240 - len(tag) - len(ext)]}{tag}{ext}'
            else:
                candidate = f'hms-bak-{uuid4().hex[:16]}'
            if candidate not in reserved and (not isinstance(existing, dict) or candidate not in existing):
                return candidate

    @staticmethod
    def _is_verified_file_info(
        info,
        *,
        expected_id,
        old_id,
        parent_id,
        expected_name,
        size_bytes,
        sha1,
        is_overwrite,
    ):
        if not isinstance(info, dict):
            return False
        new_id = str(info.get('file_id') or '')
        if not new_id:
            return False
        if expected_id and new_id != expected_id:
            return False
        if old_id and new_id == old_id:
            return False
        if str(info.get('parent_id') or '') != parent_id:
            return False
        if str(info.get('name') or '') != expected_name:
            return False
        actual_size = info.get('size_bytes')
        if size_bytes > 0 and (type(actual_size) is not int or actual_size != size_bytes):
            return False
        actual_sha1 = str(info.get('sha1') or '').upper()
        if sha1:
            if actual_sha1:
                if actual_sha1 != sha1:
                    return False
            elif is_overwrite and (size_bytes <= 0 or type(actual_size) is not int or actual_size != size_bytes):
                return False
        return True

    @staticmethod
    def _unverified_receipt(*, parent_id, name, size_bytes, sha1):
        return {
            'status': 'failed',
            'mode': 'failed',
            'reason': 'unverified_new_file',
            'message': '新上传文件未通过核验，已保留原文件',
            'file_id': '',
            'parent_id': parent_id,
            'name': name,
            'size_bytes': size_bytes,
            'sha1': sha1,
        }

    async def rapid_transfer_file(
        self,
        *,
        target,
        parent_id,
        challenge,
        checkpoint,
        conflict_policy='skip',
        existing_files=None,
        download=None,
        allow_direct_fallback=False,
    ):
        raw_name = target.get('name') if isinstance(target, dict) else ''
        raw_size = target.get('size_bytes') if isinstance(target, dict) else 0
        checksums = target.get('checksums') if isinstance(target, dict) and isinstance(target.get('checksums'), dict) else {}
        raw_sha1 = (target.get('sha1') if isinstance(target, dict) else '') or checksums.get('sha1') or ''
        sha1 = str(raw_sha1).upper()
        safe_size = raw_size if type(raw_size) is int else 0
        can_direct = bool(allow_direct_fallback and download is not None)
        try:
            parent_id = _p115_identifier(parent_id or '0')
            name = _p115_name(raw_name)
        except Exception:
            return {
                'status': 'failed', 'reason': 'invalid_digest', 'mode': 'failed',
                'message': '缺少有效的文件大小或 SHA1', 'file_id': '',
                'parent_id': str(parent_id or '0'), 'name': str(raw_name or ''),
                'size_bytes': safe_size, 'sha1': '',
            }
        has_sha1 = bool(re.fullmatch(r'[A-F0-9]{40}', sha1))
        if not can_direct:
            if type(raw_size) is not int or raw_size <= 0 or not has_sha1:
                return {
                    'status': 'failed', 'reason': 'invalid_digest', 'mode': 'failed',
                    'message': '缺少有效的文件大小或 SHA1', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': safe_size, 'sha1': '',
                }
        elif type(raw_size) is not int or raw_size < 0:
            return {
                'status': 'failed', 'reason': 'invalid_digest', 'mode': 'failed',
                'message': '缺少有效的文件大小或 SHA1', 'file_id': '',
                'parent_id': parent_id, 'name': name, 'size_bytes': 0, 'sha1': '',
            }
        elif has_sha1 and raw_size <= 0:
            return {
                'status': 'failed', 'reason': 'invalid_digest', 'mode': 'failed',
                'message': '缺少有效的文件大小或 SHA1', 'file_id': '',
                'parent_id': parent_id, 'name': name, 'size_bytes': safe_size, 'sha1': '',
            }
        if conflict_policy not in ('skip', 'rename', 'overwrite'):
            raise _p115_error('不支持的冲突处理策略')
        size_bytes = raw_size
        checkpoint()
        if existing_files is None:
            existing_files = await self.list_existing_files(parent_id=parent_id, checkpoint=checkpoint)
        final_name = name
        upload_name = name
        overwrite_existing = None
        existing = existing_files.get(name) if isinstance(existing_files, dict) else None
        if existing is not None:
            if conflict_policy == 'skip':
                return {
                    'status': 'skipped', 'reason': 'already_exists', 'mode': 'skipped',
                    'message': '目标目录已存在同名文件',
                    'file_id': str(existing.get('file_id') or ''),
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }
            if conflict_policy == 'rename':
                final_name = self._next_conflict_name(name, existing_files)
                upload_name = final_name
            elif conflict_policy == 'overwrite':
                existing_size = existing.get('size_bytes')
                existing_sha1 = str(existing.get('sha1') or '').upper()
                if has_sha1 and size_bytes > 0 and type(existing_size) is int and existing_size == size_bytes and existing_sha1 and existing_sha1 == sha1:
                    return {
                        'status': 'skipped', 'reason': 'already_identical', 'mode': 'skipped',
                        'message': '目标目录已存在相同内容文件',
                        'file_id': str(existing.get('file_id') or ''),
                        'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                    }
                overwrite_existing = existing
                upload_name = self._temp_overwrite_name(name, existing_files)

        cached_resource = None

        async def get_resource():
            nonlocal cached_resource
            if cached_resource is None:
                cached_resource = await download()
            return cached_resource

        buffered_data = None
        if not has_sha1:
            resource = await get_resource()
            checkpoint()
            res_size = resource.get('size_bytes') if isinstance(resource, dict) else None
            expected_size = size_bytes if size_bytes > 0 else (res_size if type(res_size) is int and res_size > 0 else 0)
            sha1, actual_size, buffered_data = await self._hash_source_stream(
                resource, expected_size=expected_size, checkpoint=checkpoint
            )
            if actual_size <= 0:
                return {
                    'status': 'failed', 'reason': 'invalid_digest', 'mode': 'failed',
                    'message': '源文件为空，无法上传', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': 0, 'sha1': '',
                }
            size_bytes = actual_size
            has_sha1 = True
            if overwrite_existing is not None:
                existing_size = overwrite_existing.get('size_bytes')
                existing_sha1 = str(overwrite_existing.get('sha1') or '').upper()
                if type(existing_size) is int and existing_size == size_bytes and existing_sha1 and existing_sha1 == sha1:
                    return {
                        'status': 'skipped', 'reason': 'already_identical', 'mode': 'skipped',
                        'message': '目标目录已存在相同内容文件',
                        'file_id': str(overwrite_existing.get('file_id') or ''),
                        'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                    }

        upload_target = {**target, 'name': upload_name, 'size_bytes': size_bytes, 'sha1': sha1}
        reply = await self._instant_upload(upload_target, parent_id, checkpoint=checkpoint)
        mode = None
        if reply.get('status') == 2:
            mode = 'instant_reuse'
        elif reply.get('status') == 7:
            sign_key = str(reply.get('sign_key') or '')
            sign_check = str(reply.get('sign_check') or '')
            if not sign_key or not sign_check:
                return {
                    'status': 'failed', 'reason': 'secondary_verify_failed', 'mode': 'failed',
                    'message': '秒传二次校验未通过', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }
            signature = None
            if buffered_data is not None:
                match = _RANGE_RE.fullmatch(sign_check)
                if match and 0 <= int(match[1]) <= int(match[2]) and int(match[2]) < len(buffered_data) and int(match[2]) - int(match[1]) < _MAX_RANGE_SIGN_BYTES:
                    signature = hashlib.sha1(buffered_data[int(match[1]):int(match[2]) + 1]).hexdigest().upper()
            elif challenge is not None:
                try:
                    signature = await challenge({'algorithm': 'sha1', 'range': sign_check})
                except Exception:
                    if not can_direct:
                        raise
                    signature = None
                if (not isinstance(signature, str) or not re.fullmatch(r'[A-Fa-f0-9]{40}', signature)) and can_direct:
                    signature = await self._range_sha1_from_url(await get_resource(), sign_check, checkpoint)
            elif can_direct:
                signature = await self._range_sha1_from_url(await get_resource(), sign_check, checkpoint)
            if not isinstance(signature, str) or not re.fullmatch(r'[A-Fa-f0-9]{40}', signature):
                return {
                    'status': 'failed', 'reason': 'secondary_verify_failed', 'mode': 'failed',
                    'message': '秒传二次校验未通过', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }
            checkpoint()
            reply = await self._instant_upload(
                upload_target, parent_id, sign_key=sign_key, sign_val=signature.upper(), checkpoint=checkpoint
            )
            if reply.get('status') == 2:
                mode = 'instant_sign'
            elif not (can_direct and reply.get('status') == 1):
                return {
                    'status': 'failed', 'reason': 'secondary_verify_failed', 'mode': 'failed',
                    'message': '秒传二次校验未通过', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }
        if mode is None:
            if can_direct:
                resource = cached_resource if buffered_data is not None else await get_resource()
                checkpoint()
                if buffered_data is not None or _has_oss_target(reply):
                    receipt = await self._upload_with_oss_or_sample(
                        resource, upload_target, parent_id, checkpoint,
                        init_reply=reply, buffered_data=buffered_data,
                    )
                    reply = receipt if isinstance(receipt, dict) else None
                else:
                    await self._upload_source(resource, upload_target, parent_id, checkpoint)
                    reply = None
                mode = 'direct'
            else:
                status_code = reply.get('status') if isinstance(reply, dict) else None
                return {
                    'status': 'failed', 'reason': 'rapid_not_matched', 'mode': 'failed',
                    'message': f'上游未命中秒传（status={status_code}）', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }

        is_overwrite = overwrite_existing is not None
        old_id = str(overwrite_existing.get('file_id') or '') if is_overwrite else ''
        if is_overwrite and not old_id:
            return self._unverified_receipt(parent_id=parent_id, name=name, size_bytes=size_bytes, sha1=sha1)

        data_obj = reply.get('data') if isinstance(reply, dict) and isinstance(reply.get('data'), dict) else {}
        raw_fid = str(
            (reply.get('file_id') or reply.get('fid') or data_obj.get('file_id') or data_obj.get('fid') or '')
            if isinstance(reply, dict) else ''
        )
        if is_overwrite and raw_fid and raw_fid == old_id:
            return self._unverified_receipt(parent_id=parent_id, name=name, size_bytes=size_bytes, sha1=sha1)

        info = None
        verified_via_file_info = False
        if raw_fid:
            try:
                candidate = await self._file_info(raw_fid)
            except Exception as exc:
                if getattr(exc, 'error_type', '') == 'TaskCancelled':
                    raise
                return self._unverified_receipt(parent_id=parent_id, name=final_name, size_bytes=size_bytes, sha1=sha1)
            if not self._is_verified_file_info(
                candidate,
                expected_id=raw_fid,
                old_id=old_id,
                parent_id=parent_id,
                expected_name=upload_name,
                size_bytes=size_bytes,
                sha1=sha1,
                is_overwrite=is_overwrite,
            ):
                return self._unverified_receipt(parent_id=parent_id, name=final_name, size_bytes=size_bytes, sha1=sha1)
            info = candidate
            verified_via_file_info = True
        else:
            try:
                candidate = await self._received_file(parent_id, upload_target, checkpoint)
            except Exception as exc:
                if getattr(exc, 'error_type', '') == 'TaskCancelled':
                    raise
                return self._unverified_receipt(parent_id=parent_id, name=final_name, size_bytes=size_bytes, sha1=sha1)
            if not self._is_verified_file_info(
                candidate,
                expected_id='',
                old_id=old_id,
                parent_id=parent_id,
                expected_name=upload_name,
                size_bytes=size_bytes,
                sha1=sha1,
                is_overwrite=is_overwrite,
            ):
                return self._unverified_receipt(parent_id=parent_id, name=final_name, size_bytes=size_bytes, sha1=sha1)
            info = candidate

        new_id = str(info.get('file_id') or '')
        if not new_id or (old_id and new_id == old_id):
            return self._unverified_receipt(parent_id=parent_id, name=final_name, size_bytes=size_bytes, sha1=sha1)

        cleanup_pending = False
        if is_overwrite:
            if not verified_via_file_info:
                try:
                    info = await self._file_info(new_id)
                except Exception as exc:
                    if getattr(exc, 'error_type', '') == 'TaskCancelled':
                        raise
                    return self._unverified_receipt(parent_id=parent_id, name=name, size_bytes=size_bytes, sha1=sha1)
                if not self._is_verified_file_info(
                    info,
                    expected_id=new_id,
                    old_id=old_id,
                    parent_id=parent_id,
                    expected_name=upload_name,
                    size_bytes=size_bytes,
                    sha1=sha1,
                    is_overwrite=True,
                ):
                    return self._unverified_receipt(parent_id=parent_id, name=name, size_bytes=size_bytes, sha1=sha1)

            backup_name = self._backup_overwrite_name(name, existing_files, exclude=(upload_name,))
            organize = P115OrganizeAdapter(self._cookie, client=self._client)
            checkpoint()
            try:
                await organize.batch_rename({old_id: backup_name}, current_names={old_id: name})
            except Exception as exc:
                if getattr(exc, 'error_type', '') == 'TaskCancelled':
                    raise
                return {
                    'status': 'failed', 'mode': 'failed', 'reason': 'overwrite_backup_failed',
                    'message': '原文件备份重命名失败，已停止覆盖', 'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }
            checkpoint()
            try:
                await organize.batch_rename({new_id: name}, current_names={new_id: upload_name})
            except Exception as exc:
                if getattr(exc, 'error_type', '') == 'TaskCancelled':
                    raise
                rollback_ok = True
                try:
                    await organize.batch_rename({old_id: name}, current_names={old_id: backup_name})
                except Exception:
                    rollback_ok = False
                receipt = {
                    'status': 'failed', 'mode': 'failed', 'reason': 'overwrite_rename_failed',
                    'message': (
                        '新文件重命名失败，已尝试恢复原文件'
                        if rollback_ok
                        else '新文件重命名失败，且恢复原文件失败，请人工核对目标目录'
                    ),
                    'file_id': '',
                    'parent_id': parent_id, 'name': name, 'size_bytes': size_bytes, 'sha1': sha1,
                }
                if not rollback_ok:
                    receipt['outcome_unknown'] = True
                return receipt
            checkpoint()
            try:
                after_info = await self._file_info(new_id)
            except Exception as exc:
                if getattr(exc, 'error_type', '') == 'TaskCancelled':
                    raise
                after_info = None
            if not self._is_verified_file_info(
                after_info,
                expected_id=new_id,
                old_id=old_id,
                parent_id=parent_id,
                expected_name=name,
                size_bytes=size_bytes,
                sha1=sha1,
                is_overwrite=True,
            ):
                rollback_ok = True
                try:
                    await organize.batch_rename({new_id: upload_name}, current_names={new_id: name})
                except Exception:
                    rollback_ok = False
                try:
                    await organize.batch_rename({old_id: name}, current_names={old_id: backup_name})
                except Exception:
                    rollback_ok = False
                receipt = self._unverified_receipt(parent_id=parent_id, name=name, size_bytes=size_bytes, sha1=sha1)
                if not rollback_ok:
                    receipt['outcome_unknown'] = True
                    receipt['message'] = '新上传文件未通过核验，且回滚原文件失败，请人工核对目标目录'
                return receipt
            info = after_info
            checkpoint()
            try:
                await organize.delete_files([old_id], parent_cid=parent_id)
            except Exception as exc:
                if getattr(exc, 'error_type', '') == 'TaskCancelled':
                    raise
                cleanup_pending = True

        verified_size = info['size_bytes'] if type(info.get('size_bytes')) is int else size_bytes
        result = {
            'status': 'succeeded',
            'mode': mode,
            'file_id': new_id,
            'parent_id': str(info.get('parent_id') or parent_id),
            'name': str(info.get('name') or final_name),
            'size_bytes': int(verified_size),
            'sha1': str(info.get('sha1') or sha1).upper(),
            'pickcode': str(info.get('pickcode') or ''),
        }
        if cleanup_pending:
            result['cleanup_pending'] = True
            result['cleanup_warning'] = f'旧文件（{old_id}）清理失败，请手动删除备份文件'
        return result

    async def move_file(self, *, target, parent_id, download, challenge, checkpoint):
        target = {**target, 'sha1': str(target.get('checksums', {}).get('sha1') or '').upper()}
        if not re.fullmatch('[A-F0-9]{40}', target['sha1']) or target['size_bytes'] <= 0:
            raise _p115_error('115 搬家需要有效的文件大小和 SHA1')
        checkpoint()
        parent_id = _p115_identifier(parent_id or '0')
        _p115_name(target['name'])
        rows = await self.browse(parent_id)
        matching = [n for n in rows if not n['is_dir'] and n['name'] == target['name']]
        if matching:
            # Repeated execution reconciles the real destination before any mutation.
            info = await self._received_file(parent_id, target, checkpoint)
            return {**info, 'mode': 'instant_reuse'}
        mode = 'direct'
        reply = None
        if target['size_bytes'] >= 1024 * 1024:
            reply = await self._instant_upload(target, parent_id, checkpoint=checkpoint)
            if reply.get('status') == 7:
                signature = await challenge({'algorithm': 'sha1', 'range': str(reply.get('sign_check', ''))})
                if not re.fullmatch('[A-Fa-f0-9]{40}', signature):
                    raise _p115_error()
                reply = await self._instant_upload(
                    target, parent_id, sign_key=str(reply['sign_key']), sign_val=signature.upper(), checkpoint=checkpoint
                )
                if reply.get('status') != 2:
                    raise _p115_error('秒传二次校验未完成')
                mode = 'instant_sign'
            elif reply.get('status') == 2:
                mode = 'instant_reuse'
        if mode == 'direct':
            resource = await download()
            checkpoint()
            if _has_oss_target(reply):
                await self._upload_with_oss_or_sample(resource, target, parent_id, checkpoint, init_reply=reply)
            else:
                await self._upload_source(resource, target, parent_id, checkpoint)
        info = await self._received_file(parent_id, target, checkpoint)
        return {**info, 'mode': mode}

    async def _get_oss_sts_token(self, checkpoint):
        cached = getattr(self, '_cached_oss_sts', None)
        now = time()
        if isinstance(cached, dict) and now < float(cached.get('expires_at', 0)) - 60:
            return cached
        checkpoint()
        async with self._client.stream(
            'GET',
            'https://uplb.115.com/3.0/gettoken.php',
            headers={'Cookie': self._cookie, 'User-Agent': _UPLOAD_STS_UA, 'Accept': 'application/json', 'Accept-Encoding': 'identity'},
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise _p115_error('获取上传凭据失败')
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                if len(body) > 256 * 1024:
                    raise _p115_error('获取上传凭据失败')
        try:
            payload = json.loads(body)
        except ValueError:
            raise _p115_error('上传凭据响应无效') from None
        if not isinstance(payload, dict):
            raise _p115_error('上传凭据响应无效')
        source = payload.get('data') if isinstance(payload.get('data'), dict) and not payload.get('AccessKeyId') else payload
        ak = source.get('AccessKeyId')
        sk = source.get('AccessKeySecret')
        st = source.get('SecurityToken')
        if not all(isinstance(v, str) and v for v in (ak, sk, st)):
            raise _p115_error('上传凭据响应缺少必要字段')
        exp_raw = source.get('Expiration')
        expires_at = now + 1800
        if isinstance(exp_raw, str) and exp_raw.strip():
            try:
                expires_at = datetime.fromisoformat(exp_raw.strip().replace('Z', '+00:00')).timestamp()
            except ValueError:
                expires_at = now + 1800
        token = {'AccessKeyId': ak, 'AccessKeySecret': sk, 'SecurityToken': st, 'expires_at': expires_at}
        self._cached_oss_sts = token
        return token

    async def _range_sha1_from_url(self, resource, byte_range, checkpoint):
        match = _RANGE_RE.fullmatch(str(byte_range or ''))
        if not match or not 0 <= int(match[1]) <= int(match[2]) or int(match[2]) - int(match[1]) >= _MAX_RANGE_SIGN_BYTES:
            raise _p115_error('源文件校验范围无效')
        url, base_headers = _validate_source_url(resource)
        expected_len = int(match[2]) - int(match[1]) + 1
        checkpoint()
        async with self._client.stream('GET', url, headers={**base_headers, 'Range': 'bytes=' + byte_range}, follow_redirects=False) as response:
            if response.status_code != 206 or response.headers.get('content-range', '').split('/')[0] != 'bytes ' + byte_range:
                raise _p115_error('源文件分片校验读取失败')
            content = bytearray()
            async for chunk in response.aiter_bytes():
                checkpoint()
                content.extend(chunk)
                if len(content) > _MAX_RANGE_SIGN_BYTES:
                    raise _p115_error('源文件分片校验超出大小上限')
        if len(content) != expected_len:
            raise _p115_error('源文件分片校验长度不一致')
        return hashlib.sha1(content).hexdigest().upper()

    async def _hash_source_stream(self, resource, *, expected_size, checkpoint):
        url, headers = _validate_source_url(resource)
        buffer_allowed = expected_size <= _IN_MEMORY_BUF_LIMIT
        buf = bytearray() if buffer_allowed else None
        digest = hashlib.sha1()
        size = 0
        async with self._client.stream('GET', url, headers=headers, follow_redirects=False) as response:
            if response.status_code != 200:
                raise _p115_error('源文件读取失败')
            async for block in response.aiter_bytes(1024 * 1024):
                checkpoint()
                size += len(block)
                digest.update(block)
                if buf is not None:
                    if len(buf) + len(block) <= _IN_MEMORY_BUF_LIMIT:
                        buf.extend(block)
                    else:
                        buf = None
        return digest.hexdigest().upper(), size, buf

    async def _oss_put_object(self, *, bucket, object_key, callback, data, checkpoint):
        sts = await self._get_oss_sts_token(checkpoint)
        cb_headers = _extract_oss_callback_headers(callback)
        headers = _build_oss_v1_headers(
            method='PUT',
            bucket=bucket,
            object_key=object_key,
            access_key_id=sts['AccessKeyId'],
            access_key_secret=sts['AccessKeySecret'],
            security_token=sts['SecurityToken'],
            content_type='application/octet-stream',
            extra_headers=cb_headers,
        )
        endpoint = f'https://{bucket}.oss-cn-shenzhen.aliyuncs.com/{quote(object_key, safe="/")}'
        checkpoint()
        payload = bytes(data)
        async with self._client.stream('PUT', endpoint, content=payload, headers={**headers, 'Content-Length': str(len(payload))}, follow_redirects=False) as response:
            if response.status_code != 200:
                raise _p115_error('文件上传未确认，请重新核实目标目录')
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                if len(body) > 1024 * 1024:
                    raise _p115_error()
        checkpoint()
        return _parse_oss_receipt(bytes(body), has_callback=bool(cb_headers))

    async def _oss_abort_multipart(self, *, bucket, object_key, upload_id):
        try:
            sts = await self._get_oss_sts_token(lambda: None)
            subresource = f'uploadId={upload_id}'
            headers = _build_oss_v1_headers(
                method='DELETE',
                bucket=bucket,
                object_key=object_key,
                access_key_id=sts['AccessKeyId'],
                access_key_secret=sts['AccessKeySecret'],
                security_token=sts['SecurityToken'],
                subresource=subresource,
            )
            endpoint = f'https://{bucket}.oss-cn-shenzhen.aliyuncs.com/{quote(object_key, safe="/")}?{subresource}'
            async with self._client.stream('DELETE', endpoint, headers=headers, follow_redirects=False) as response:
                await response.aread()
        except Exception:
            pass

    async def _oss_multipart_upload(self, *, bucket, object_key, callback, part_iter, checkpoint, verify_fn=None):
        encoded_key = quote(object_key, safe='/')
        base_url = f'https://{bucket}.oss-cn-shenzhen.aliyuncs.com/{encoded_key}'
        sts = await self._get_oss_sts_token(checkpoint)
        init_headers = _build_oss_v1_headers(
            method='POST',
            bucket=bucket,
            object_key=object_key,
            access_key_id=sts['AccessKeyId'],
            access_key_secret=sts['AccessKeySecret'],
            security_token=sts['SecurityToken'],
            content_type='application/octet-stream',
            subresource='uploads',
        )
        checkpoint()
        async with self._client.stream('POST', f'{base_url}?uploads', headers=init_headers, follow_redirects=False) as response:
            if response.status_code != 200:
                raise _p115_error('分片上传初始化失败')
            init_body = bytearray()
            async for block in response.aiter_bytes():
                init_body.extend(block)
                if len(init_body) > 256 * 1024:
                    raise _p115_error('分片上传初始化响应过大')
        upload_id = _parse_oss_upload_id(bytes(init_body))
        completed = False
        uploaded_parts = []
        try:
            part_number = 0
            async for chunk in part_iter:
                if not chunk:
                    continue
                part_number += 1
                checkpoint()
                sts = await self._get_oss_sts_token(checkpoint)
                subresource = f'partNumber={part_number}&uploadId={upload_id}'
                part_headers = _build_oss_v1_headers(
                    method='PUT',
                    bucket=bucket,
                    object_key=object_key,
                    access_key_id=sts['AccessKeyId'],
                    access_key_secret=sts['AccessKeySecret'],
                    security_token=sts['SecurityToken'],
                    content_type='application/octet-stream',
                    subresource=subresource,
                )
                part_bytes = bytes(chunk)
                async with self._client.stream(
                    'PUT',
                    f'{base_url}?{subresource}',
                    content=part_bytes,
                    headers={**part_headers, 'Content-Length': str(len(part_bytes))},
                    follow_redirects=False,
                ) as response:
                    if response.status_code != 200:
                        raise _p115_error('分片上传失败')
                    etag = str(response.headers.get('etag') or '').strip()
                    await response.aread()
                if not etag:
                    raise _p115_error('分片上传缺少 ETag')
                uploaded_parts.append((part_number, etag))
            if not uploaded_parts:
                raise _p115_error('源文件为空，无法完成分片上传')
            if verify_fn is not None:
                verify_fn()
            xml_parts = ['<CompleteMultipartUpload>']
            for num, etag in uploaded_parts:
                safe_etag = etag.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')
                xml_parts.append(f'<Part><PartNumber>{num}</PartNumber><ETag>{safe_etag}</ETag></Part>')
            xml_parts.append('</CompleteMultipartUpload>')
            xml_body = ''.join(xml_parts).encode('utf-8')
            cb_headers = _extract_oss_callback_headers(callback)
            sts = await self._get_oss_sts_token(checkpoint)
            subresource = f'uploadId={upload_id}'
            complete_headers = _build_oss_v1_headers(
                method='POST',
                bucket=bucket,
                object_key=object_key,
                access_key_id=sts['AccessKeyId'],
                access_key_secret=sts['AccessKeySecret'],
                security_token=sts['SecurityToken'],
                content_type='application/xml',
                subresource=subresource,
                extra_headers=cb_headers,
            )
            checkpoint()
            async with self._client.stream(
                'POST',
                f'{base_url}?{subresource}',
                content=xml_body,
                headers={**complete_headers, 'Content-Length': str(len(xml_body))},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise _p115_error('分片上传合并未确认，请重新核实目标目录')
                body = bytearray()
                async for block in response.aiter_bytes():
                    body.extend(block)
                    if len(body) > 1024 * 1024:
                        raise _p115_error()
            completed = True
            checkpoint()
            return _parse_oss_receipt(bytes(body), has_callback=bool(cb_headers))
        finally:
            if not completed:
                await self._oss_abort_multipart(bucket=bucket, object_key=object_key, upload_id=upload_id)

    async def _sample_upload_bytes(self, *, data, target, parent_id, checkpoint):
        # Sample-upload wire fields are documented by p115client.upload_file_sample.
        # Keep this protocol inside the installable plugin, never in the host.
        size = len(data)
        checkpoint()
        raw = await _p115_request_bytes(
            self._client,
            'https://uplb.115.com/3.0/sampleinitupload.php',
            data={'filename': target['name'], 'target': 'U_1_' + parent_id, 'filesize': size},
            cookie=self._cookie,
        )
        upload = json.loads(raw)
        host = str(upload.get('host', ''))
        destination = urlsplit(host)
        if (
            destination.scheme != 'https'
            or not destination.hostname
            or not destination.hostname.endswith(('.aliyuncs.com', '.115.com'))
            or destination.username
            or destination.password
        ):
            raise _p115_error('上传服务器地址无效')
        fields = {
            'name': target['name'],
            'key': upload['object'],
            'policy': upload['policy'],
            'OSSAccessKeyId': upload['accessid'],
            'success_action_status': '200',
            'callback': upload['callback'],
            'signature': upload['signature'],
        }
        boundary = 'hms' + hashlib.sha256(raw).hexdigest()[:32]
        prefix = b''.join((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode() for key, value in fields.items())
        filename = target['name'].replace('"', '_').replace('\r', '_').replace('\n', '_')
        prefix += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
        suffix = f'\r\n--{boundary}--\r\n'.encode()
        view = memoryview(data)

        async def content():
            yield prefix
            for offset in range(0, size, 1024 * 1024):
                checkpoint()
                yield bytes(view[offset:offset + 1024 * 1024])
            yield suffix

        checkpoint()
        async with self._client.stream(
            'POST',
            host,
            content=content(),
            headers={
                'Content-Type': 'multipart/form-data; boundary=' + boundary,
                'Content-Length': str(len(prefix) + size + len(suffix)),
            },
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise _p115_error('文件上传未确认，请重新核实目标目录')
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                if len(body) > 1024 * 1024:
                    raise _p115_error()
            receipt = json.loads(body)
            if receipt.get('state') not in (True, 1):
                raise _p115_error('上传回执未确认')
        checkpoint()
        return receipt

    async def _upload_with_oss_or_sample(self, resource, target, parent_id, checkpoint, *, init_reply=None, buffered_data=None):
        expected_size = target['size_bytes']
        expected_sha1 = str(target.get('sha1') or '').upper()
        use_oss = _has_oss_target(init_reply)
        if buffered_data is not None:
            if len(buffered_data) != expected_size:
                raise _p115_error('源文件大小已改变')
            if expected_sha1 and hashlib.sha1(buffered_data).hexdigest().upper() != expected_sha1:
                raise _p115_error('源文件内容校验失败')
            if use_oss:
                if len(buffered_data) <= _OSS_PART_SIZE:
                    return await self._oss_put_object(
                        bucket=init_reply['bucket'],
                        object_key=init_reply['object'],
                        callback=init_reply.get('callback'),
                        data=buffered_data,
                        checkpoint=checkpoint,
                    )
                view = memoryview(buffered_data)

                async def slice_parts():
                    for offset in range(0, len(buffered_data), _OSS_PART_SIZE):
                        yield bytes(view[offset:offset + _OSS_PART_SIZE])

                return await self._oss_multipart_upload(
                    bucket=init_reply['bucket'],
                    object_key=init_reply['object'],
                    callback=init_reply.get('callback'),
                    part_iter=slice_parts(),
                    checkpoint=checkpoint,
                )
            return await self._sample_upload_bytes(data=buffered_data, target=target, parent_id=parent_id, checkpoint=checkpoint)

        url, headers = _validate_source_url(resource)
        if use_oss and expected_size > _OSS_PART_SIZE:
            state = {'size': 0, 'digest': hashlib.sha1()}

            async def stream_parts():
                chunk = bytearray()
                async with self._client.stream('GET', url, headers=headers, follow_redirects=False) as response:
                    if response.status_code != 200:
                        raise _p115_error('源文件读取失败')
                    async for block in response.aiter_bytes(1024 * 1024):
                        checkpoint()
                        state['size'] += len(block)
                        if expected_size > 0 and state['size'] > expected_size:
                            raise _p115_error('源文件大小已改变')
                        state['digest'].update(block)
                        pos = 0
                        while pos < len(block):
                            take = min(_OSS_PART_SIZE - len(chunk), len(block) - pos)
                            chunk.extend(block[pos:pos + take])
                            pos += take
                            if len(chunk) >= _OSS_PART_SIZE:
                                yield bytes(chunk)
                                chunk.clear()
                if chunk:
                    yield bytes(chunk)

            def verify_stream():
                if expected_size > 0 and state['size'] != expected_size:
                    raise _p115_error('源文件内容校验失败')
                if expected_sha1 and state['digest'].hexdigest().upper() != expected_sha1:
                    raise _p115_error('源文件内容校验失败')

            return await self._oss_multipart_upload(
                bucket=init_reply['bucket'],
                object_key=init_reply['object'],
                callback=init_reply.get('callback'),
                part_iter=stream_parts(),
                checkpoint=checkpoint,
                verify_fn=verify_stream,
            )

        limit = _OSS_PART_SIZE if use_oss else _IN_MEMORY_BUF_LIMIT
        if expected_size > limit:
            raise _p115_error('缺少分片上传凭据，无法纯内存上传超大文件')
        data = bytearray()
        digest = hashlib.sha1()
        async with self._client.stream('GET', url, headers=headers, follow_redirects=False) as response:
            if response.status_code != 200:
                raise _p115_error('源文件读取失败')
            async for block in response.aiter_bytes(1024 * 1024):
                checkpoint()
                if len(data) + len(block) > expected_size or len(data) + len(block) > limit:
                    raise _p115_error('源文件大小已改变')
                digest.update(block)
                data.extend(block)
        if len(data) != expected_size or (expected_sha1 and digest.hexdigest().upper() != expected_sha1):
            raise _p115_error('源文件内容校验失败')
        checkpoint()
        if use_oss:
            return await self._oss_put_object(
                bucket=init_reply['bucket'],
                object_key=init_reply['object'],
                callback=init_reply.get('callback'),
                data=data,
                checkpoint=checkpoint,
            )
        return await self._sample_upload_bytes(data=data, target=target, parent_id=parent_id, checkpoint=checkpoint)

    async def _upload_source(self, resource, target, parent_id, checkpoint):
        return await self._upload_with_oss_or_sample(resource, target, parent_id, checkpoint)


class P115PeerFileAdapter(P115GatewayAdapter):
    async def stat_file(self, *, file_id, checkpoint):
        checkpoint()
        info = await self._file_info(_p115_identifier(file_id))
        return {
            'file_id': str(info['file_id']),
            'parent_id': str(info.get('parent_id') or '0'),
            'name': str(info['name']),
            'is_dir': False,
            'size_bytes': int(info.get('size_bytes') or 0),
            'sha1': str(info.get('sha1') or '').upper(),
            'pickcode': str(info.get('pickcode') or ''),
        }

    async def list_children(self, *, parent_id, checkpoint):
        checkpoint()
        parent_id = _p115_identifier(parent_id or '0')
        rows = await self.browse(parent_id)
        file_meta = getattr(self, 'file_meta', None) or {}
        items = []
        for row in rows:
            meta = file_meta.get(row['file_id']) or {}
            items.append({
                'file_id': str(row['file_id']),
                'parent_id': str(row.get('parent_id') or parent_id),
                'name': str(row['name']),
                'is_dir': bool(row.get('is_dir')),
                'size_bytes': int(row.get('size_bytes') or 0),
                'sha1': str(meta.get('sha1') or row.get('sha1') or '').upper(),
                'pickcode': str(meta.get('pickcode') or row.get('pickcode') or ''),
            })
        return items

    async def _node_pickcode(self, node, checkpoint):
        pickcode = str((node or {}).get('pickcode') or '')
        if not pickcode and (node or {}).get('file_id'):
            checkpoint()
            info = await self._file_info(_p115_identifier(str(node['file_id'])))
            pickcode = str(info.get('pickcode') or '')
        return pickcode

    async def resolve(self, *, node, user_agent, checkpoint):
        pickcode = await self._node_pickcode(node, checkpoint)
        ua = user_agent or _FILE_USER_AGENT
        return await super().resolve(
            target={'kind': 'pickcode', 'pickcode': pickcode},
            user_agent=ua,
            temporary=False,
            duplicate=False,
            folder_name='',
            lease_key='',
            record_lease=lambda _: None,
            sign_range=None,
            checkpoint=checkpoint,
            head=True,
        )

    async def challenge(self, *, node, challenge, user_agent, checkpoint):
        if not isinstance(challenge, dict) or challenge.get('algorithm') != 'sha1':
            raise _p115_error('不支持此文件校验方式')
        pickcode = await self._node_pickcode(node, checkpoint)
        ua = user_agent or _FILE_USER_AGENT
        return await self.range_sha1(
            pickcode=pickcode,
            byte_range=challenge.get('range', ''),
            user_agent=ua,
            checkpoint=checkpoint,
        )


class P115ResourceActionAdapter(P115OfflineAdapter):
    async def execute(self, *, action, resource, target, checkpoint, payload=None):
        if action not in ('offline', 'download') or resource.get('platform') not in ('magnet', 'ed2k') or not target:
            raise _p115_error('此资源不支持离线下载')
        directory = str(target.get('directory_id') or '')
        if not re.fullmatch('[1-9][0-9]{0,24}', directory):
            raise _p115_error('请为离线下载配置非根目录')
        target_url = payload.url if payload is not None and getattr(payload, 'url', '') else resource['normalized_url']
        checkpoint()
        await self.add_task_url(url=target_url, directory_id=directory)
        checkpoint()
        return {'submitted_count': 1, 'directory_id': directory, 'items': [{'platform': resource['platform'], 'normalized_url': target_url}]}
