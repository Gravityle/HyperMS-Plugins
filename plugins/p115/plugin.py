"""Standalone 115 drive plugin package for HyperMS.

Thin entrypoint assembling the modular 115 subpackage (``plugins/p115/modules``)
into ``P115Plugin`` plus owned-resource/gateway adapters without importing
``hms.plugins.builtin_*`` or ``hms.drives.p115*``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from time import time
from urllib.parse import urlencode, urlsplit
import zlib

from hms.sdk.v1.drives import RecognitionMatch

from .modules.rsa import decode as _rsa_decode, encode as _rsa_encode
from .modules.client import (
    P115IndexChangeAdapter,
    P115ReadAdapter,
    _error as _p115_error,
    _identifier as _p115_identifier,
    _json as _p115_json,
    _name as _p115_name,
    _number as _p115_number,
    _request_bytes as _p115_request_bytes,
)
from .modules.login import APPS as _LOGIN_APPS, P115LoginAdapter
from .modules.share import P115ShareReader
from .modules.file_protocol import (
    P115FileResourceAdapter,
    USER_AGENT as _FILE_USER_AGENT,
    _ENDPOINT as _FILE_ENDPOINT,
    _download_policy as _file_download_policy,
    _unique_object as _file_unique_object,
)
from .modules.share_playback import (
    P115CurrentSharePlaybackAdapter,
    P115SharePlaybackAdapter,
    _resolve_resource as _sp_resolve_resource,
)
from .modules.transfer import P115TransferAdapter
from .modules.offline import P115OfflineAdapter
from .modules.cloud_share import (
    P115CloudShareAdapter,
    parse_and_normalize_p115_cookie,
    verify_p115_cookie_account,
)
from .modules.organize import P115OrganizeAdapter
from .modules.recognizer import (
    extract_ed2k_spans as _rec_ed2k_spans,
    recognize_ed2k_link as _rec_recognize_ed2k,
    recognize_magnet_link as _rec_recognize_magnet,
    recognize_share_link as _rec_recognize_p115_share_link,
)


# ---------------------------------------------------------------------------
# Plugin entry class
# ---------------------------------------------------------------------------

class P115CompanionAdapter(P115FileResourceAdapter):
    async def _download(self, resource, maximum):
        if type(maximum) is not int or not 0 < maximum <= 64 * 1024 * 1024:
            raise _p115_error()
        data = bytearray()
        async with self._client.stream('GET', resource.url, headers=resource.headers, follow_redirects=False) as response:
            if response.status_code != 200:
                raise _p115_error()
            async for block in response.aiter_bytes():
                data.extend(block)
                if len(data) > maximum:
                    raise _p115_error('伴随文件超过下载大小上限')
        if not data:
            raise _p115_error()
        return bytes(data)

    async def read_owned(self, *, parent_id, file_id, maximum):
        return await self._download(await self.resolve(parent_id=parent_id,file_id=file_id),maximum)

    async def read_share(self, *, share_code, receive_code, parent_id, file_id, maximum):
        resource, _ = await _sp_resolve_resource(self._client,parent_id=parent_id,file_id=file_id,
            share_code=share_code,receive_code=receive_code,credential=self._cookie,user_agent=_FILE_USER_AGENT)
        return await self._download(resource,maximum)


class P115GatewayAdapter(P115FileResourceAdapter):
    """Legacy wire formats and cloud mutations are confined to this independent package."""
    poll_interval = 3

    @staticmethod
    def decode_legacy(prefix, value):
        if not isinstance(value,str) or len(value)>4096:
            return None
        if prefix=='e':
            match=re.fullmatch(r'(?:(\d{1,20})\|)?([0-9a-fA-F]{32}|[0-9a-fA-F]{40})',value)
            return {'kind':'ed2k','url':f'ed2k://|file|ed2k|{match[1] or 0}|{match[2]}|/'} if match else None
        if prefix not in {'s','d'}:
            return None
        match=re.fullmatch(r'115seed\.([0-9a-fA-F]{40})\.([1-9]\d{0,18})\.([A-Za-z0-9_-]+)',value)
        if match:
            try:
                name=base64.urlsafe_b64decode(match[3]+'='*(-len(match[3])%4)).decode('utf-8')
                _p115_name(name)
                return {'kind':'seed','name':name,'size_bytes':int(match[2]),'sha1':match[1].upper()}
            except Exception:
                return None
        match=re.fullmatch(r'([A-Za-z0-9]{1,64})_([A-Za-z0-9]{0,16})_([1-9]\d{0,24})',value)
        if match:
            return {'kind':'share','share_code':match[1],'receive_code':match[2],'file_id':match[3]}
        if re.fullmatch(r'[a-zA-Z0-9]{17,18}',value):
            return {'kind':'pickcode','pickcode':value}
        return None

    async def _file_info(self, file_id):
        payload=await _p115_json(self._client,'https://webapi.115.com/files/get_info',
            params={'file_id':_p115_identifier(file_id)},cookie=self._cookie)
        data=payload.get('data')
        row=data[0] if isinstance(data,list) and len(data)==1 else data
        if not isinstance(row,dict):
            raise _p115_error()
        identity=str(row.get('file_id') or row.get('fid') or row.get('id') or '')
        if identity!=file_id:
            raise _p115_error()
        return {'file_id':identity,'parent_id':str(row.get('parent_id') or row.get('cid') or row.get('pid') or '0'),
            'name':_p115_name(row.get('file_name') or row.get('name') or row.get('n')),
            'size_bytes':_p115_number(row.get('file_size') or row.get('size') or row.get('s') or 0),
            'sha1':str(row.get('sha1') or row.get('sha') or '').upper(),
            'pickcode':str(row.get('pick_code') or row.get('pickcode') or row.get('pc') or '')}

    async def _pickcode(self,pickcode,user_agent):
        if not re.fullmatch(r'[A-Za-z0-9]{1,128}',pickcode):
            raise _p115_error()
        encoded,key=_rsa_encode(json.dumps({'pickcode':pickcode},separators=(',',':')).encode())
        response=await _p115_json(self._client,_FILE_ENDPOINT,params={'t':int(time())},
            data={'data':encoded},cookie=self._cookie,user_agent=user_agent)
        data=json.loads(_rsa_decode(response['data'],key),object_pairs_hook=_file_unique_object)
        if not isinstance(data,dict) or len(data)!=1:
            raise _p115_error()
        file_id,row=next(iter(data.items()))
        _p115_identifier(file_id)
        if not isinstance(row,dict) or row.get('pick_code')!=pickcode:
            raise _p115_error()
        url=row['url']['url']
        headers,expiry=_file_download_policy(url,int(time()),user_agent)
        return {'file_id':file_id,'name':_p115_name(row['file_name']),'size_bytes':_p115_number(row['file_size']),
            'url':url,'headers':headers,'expires_at':expiry,'drive_type':'115'}

    async def _folder(self,parent,name,checkpoint):
        checkpoint()
        adapter=P115OrganizeAdapter(self._cookie,client=self._client)
        identity,created=await adapter._create_folder_detail(parent,name)
        checkpoint()
        return identity,created

    async def _temporary_folder(self,folder_name,lease_key,record_lease,checkpoint):
        root,_=await self._folder('0',folder_name,checkpoint)
        name='hms-'+lease_key
        folder,created=await self._folder(root,name,checkpoint)
        if not created:
            raise _p115_error('临时播放目录发生冲突')
        lease={'folder_id':folder,'parent_id':root,'name':name,'files':[]}
        record_lease(lease)
        return lease

    async def _received_file(self,folder,source,checkpoint):
        checkpoint()
        rows=await self.browse(folder)
        candidates=[n for n in rows if not n['is_dir'] and n['name']==source['name'] and n['size_bytes']==source['size_bytes']]
        if len(candidates)!=1:
            raise _p115_error('无法核实临时播放副本')
        checkpoint()
        info=await self._file_info(candidates[0]['file_id'])
        if (info['parent_id']!=folder or not info['pickcode']
                or source.get('sha1') and info['sha1']!=source['sha1']):
            raise _p115_error('临时副本与原文件不一致')
        return info

    async def resolve(self, *, target, user_agent, temporary, duplicate, folder_name,
                      lease_key,record_lease,sign_range,checkpoint,head=False):
        kind=target.get('kind')
        checkpoint()
        if kind=='share':
            if temporary:
                source=await self._share_source(target,checkpoint)
            else:
                resource,_=await _sp_resolve_resource(self._client,parent_id=target.get('parent_id','0'),
                file_id=target['file_id'],share_code=target['share_code'],receive_code=target.get('receive_code',''),
                credential=self._cookie,user_agent=user_agent)
            if not temporary:
                return {**resource.model_dump(),'drive_type':'115'}
            lease=await self._temporary_folder(folder_name,lease_key,record_lease,checkpoint)
            checkpoint()
            transfer=P115TransferAdapter(self._cookie,client=self._client)
            await transfer.transfer_file(share_code=target['share_code'],receive_code=target.get('receive_code',''),
                file_id=target['file_id'],directory_id=lease['folder_id'])
            info=await self._received_file(lease['folder_id'],source,checkpoint)
            lease['files']=[info];record_lease(lease)
            return await self._pickcode(info['pickcode'],user_agent)
        if kind=='pickcode':
            result=await self._pickcode(target['pickcode'],user_agent)
            if not temporary or not duplicate:
                return result
            source=await self._file_info(result['file_id'])
            lease=await self._temporary_folder(folder_name,lease_key,record_lease,checkpoint)
            checkpoint()
            await _p115_json(self._client,'https://webapi.115.com/files/copy',cookie=self._cookie,
                data={'fid[0]':source['file_id'],'pid':lease['folder_id']})
            info=await self._received_file(lease['folder_id'],source,checkpoint)
            if info['file_id']==source['file_id']:
                raise _p115_error()
            lease['files']=[info];record_lease(lease)
            return await self._pickcode(info['pickcode'],user_agent)
        if kind=='ed2k':
            return await self._ed2k(target['url'],user_agent,folder_name,checkpoint,head=head)
        if kind=='seed':
            if head:
                raise _p115_error('秒传播放需由 GET 请求启动')
            await sign_range(target,'')  # Require an indexed or authenticated peer source before a cloud write.
            return await self._seed(target,user_agent,temporary,folder_name,lease_key,record_lease,sign_range,checkpoint)
        if kind=='file':
            info=await self._file_info(target['file_id'])
            if target.get('parent_id') and info['parent_id']!=target['parent_id']:
                raise _p115_error()
            return await self.resolve(target={'kind':'pickcode','pickcode':info['pickcode']},
                user_agent=user_agent,temporary=temporary,duplicate=duplicate,folder_name=folder_name,
                lease_key=lease_key,record_lease=record_lease,sign_range=sign_range,checkpoint=checkpoint,head=head)
        raise _p115_error()

    async def _share_source(self,target,checkpoint):
        reader=P115ShareReader(client=self._client)
        queue=[target.get('parent_id','0')];seen=set()
        while queue and len(seen)<512:
            parent=queue.pop(0)
            if parent in seen:raise _p115_error()
            seen.add(parent);checkpoint()
            nodes=await reader.browse(share_code=target['share_code'],receive_code=target.get('receive_code',''),parent_id=parent)
            for node in nodes:
                value=node.model_dump() if hasattr(node,'model_dump') else node
                if value['file_id']==target['file_id'] and not value['is_dir']:
                    return value
                if value['is_dir']:queue.append(value['file_id'])
        raise _p115_error('分享文件不存在或超出读取范围')

    async def cleanup(self, *, lease, checkpoint):
        checkpoint()
        folder=_p115_identifier(lease['folder_id'])
        parent=_p115_identifier(lease['parent_id'])
        if not re.fullmatch(r'hms-[0-9a-f]{32}',lease['name']):
            raise _p115_error()
        siblings=await self.browse(parent)
        matches=[n for n in siblings if n['file_id']==folder]
        if not matches:
            return {'removed':True}
        if len(matches)!=1 or matches[0]['name']!=lease['name'] or not matches[0]['is_dir']:
            return {'removed':False}
        checkpoint()
        current=await self.browse(folder)
        expected={item['file_id']:item for item in lease['files']}
        if {n['file_id'] for n in current}!=set(expected):
            return {'removed':False}
        for node in current:
            checkpoint()
            info=await self._file_info(node['file_id'])
            if any(info.get(k)!=expected[node['file_id']].get(k) for k in ('parent_id','name','size_bytes','sha1','pickcode')):
                return {'removed':False}
        checkpoint()
        adapter=P115OrganizeAdapter(self._cookie,client=self._client)
        await adapter.delete_files([folder],parent_cid=parent)
        return {'removed':True}

    async def _ed2k(self,url,user_agent,folder_name,checkpoint,*,head=False):
        match=re.fullmatch(r'ed2k://\|file\|[^|]*\|\d+\|([A-Fa-f0-9]{32,40})\|/?',url)
        if not match:
            raise _p115_error()
        wanted=match[1].lower()
        offline=P115OfflineAdapter(self._cookie,client=self._client)
        submitted=False
        for attempt in range(21):
            checkpoint()
            found=None
            for page in range(1,6):
                data=await offline.list_tasks(page=page)
                found=next((t for t in data['tasks'] if str(t.get('url','')).lower().rstrip('/').endswith('|'+wanted+'|')
                    or t.get('info_hash','').lower()==wanted),None)
                if found or page>=data['page_count']:
                    break
            if found and found['status_code']==-1:
                raise _p115_error('ED2K 离线任务失败')
            if found and found['status_code']==2 and found['file_id']:
                info=await self._file_info(found['file_id'])
                return await self._pickcode(info['pickcode'],user_agent)
            if head:
                raise _p115_error('ED2K 尚未离线完成')
            if not found and not submitted:
                folder,_=await self._folder('0',folder_name,checkpoint)
                checkpoint()
                await offline.add_task_url(url=url,directory_id=folder)
                submitted=True
            if attempt<20:
                await asyncio.sleep(self.poll_interval)
        raise _p115_error('ED2K 离线尚未完成，请稍后重试')

    async def _seed(self,target,user_agent,temporary,folder_name,lease_key,record_lease,sign_range,checkpoint):
        checkpoint()
        lease=await self._temporary_folder(folder_name,lease_key,record_lease,checkpoint) if temporary else None
        folder=lease['folder_id'] if lease else (await self._folder('0',folder_name,checkpoint))[0]
        upload=await self._instant_upload(target,folder,checkpoint=checkpoint)
        if upload.get('status')==7:
            signature=await sign_range(target,str(upload.get('sign_check','')))
            checkpoint()
            upload=await self._instant_upload(target,folder,sign_key=str(upload['sign_key']),sign_val=signature,checkpoint=checkpoint)
        if upload.get('status')!=2:
            raise _p115_error('秒传校验未完成')
        info=await self._received_file(folder,target,checkpoint)
        if lease:
            lease['files']=[info];record_lease(lease)
        return await self._pickcode(info['pickcode'],user_agent)

    async def _instant_upload(self,target,folder,*,sign_key='',sign_val='',checkpoint):
        # Independent implementation of the documented 115 init-upload wire format.
        from cryptography.hazmat.primitives.ciphers import Cipher,algorithms,modes
        checkpoint()
        identity=await _p115_json(self._client,'https://proapi.115.com/android/2.0/user/upload_key',cookie=self._cookie)
        userkey=identity['data']['userkey']
        match=re.search(r'(?:^|;)\s*UID=(\d+)_',self._cookie)
        if not match:
            raise _p115_error()
        userid=match[1];stamp=int(time());version='99.99.99.99'
        data={'appid':0,'appversion':version,'filename':_p115_name(target['name']),
            'fileid':target['sha1'].upper(),'filesize':target['size_bytes'],'target':'U_1_'+folder,
            'topupload':'true','userid':userid,'userkey':userkey,'sign_key':sign_key,'sign_val':sign_val,'t':stamp}
        inner=hashlib.sha1(f"{userid}{data['fileid']}{data['target']}0".encode()).hexdigest()
        data['sig']=hashlib.sha1((userkey+inner+'000000').encode()).hexdigest().upper()
        token_source=f"Qclm8MGWUv59TnrR0XPg{data['fileid']}{data['filesize']}{sign_key}{sign_val}{userid}{stamp}{hashlib.md5(userid.encode()).hexdigest()}{version}"
        data['token']=hashlib.md5(token_source.encode()).hexdigest()
        public=bytes.fromhex('1d030e80a178dceececda377de128d8ed9ddcf55ae61ed46ea121a1cfc81')
        token=public[:15]+bytes.fromhex('0073000000')+stamp.to_bytes(4,'little')+public[15:]+bytes.fromhex('0001000000')
        token+=(zlib.crc32(b'^j>WD3Kr?J2gLFjD4W2y@'+token)&0xffffffff).to_bytes(4,'little')
        payload=urlencode(sorted((k,v) for k,v in data.items() if v)).encode()
        padding=(-len(payload))%16
        key=bytes.fromhex('fb1a19d652f5aaf7bc651d0f69bf422f');iv=bytes.fromhex('69bf422f49960550a0ad44ec3446cb4c')
        encryptor=Cipher(algorithms.AES(key),modes.CBC(iv)).encryptor()
        wire=encryptor.update(payload+bytes([padding])*padding)+encryptor.finalize()
        checkpoint()
        async with self._client.stream('POST','https://uplb.115.com/4.0/initupload.php',
            params={'k_ec':base64.b64encode(token).decode()},content=wire,
            headers={'Cookie':self._cookie,'Content-Type':'application/x-www-form-urlencoded',
                'User-Agent':f'Mozilla/5.0 115disk/{version}'},follow_redirects=False) as response:
            if response.status_code!=200:
                raise _p115_error()
            encrypted=bytearray()
            async for block in response.aiter_bytes():
                encrypted.extend(block)
                if len(encrypted)>1024*1024:
                    raise _p115_error()
        decryptor=Cipher(algorithms.AES(key),modes.CBC(iv)).decryptor()
        plain=decryptor.update(bytes(encrypted))+decryptor.finalize()
        if plain and 0<plain[-1]<16 and plain.endswith(bytes([plain[-1]])*plain[-1]):
            plain=plain[:-plain[-1]]
        return json.loads(_gateway_lz4_blocks(plain))

    async def range_sha1(self,*,pickcode,byte_range,user_agent,checkpoint):
        match=re.fullmatch(r'(\d{1,20})-(\d{1,20})',byte_range)
        if not match or not 0<=int(match[1])<=int(match[2]) or int(match[2])-int(match[1])>=8*1024*1024:
            raise _p115_error()
        resource=await self._pickcode(pickcode,user_agent)
        checkpoint()
        async with self._client.stream('GET',resource['url'],headers={**resource['headers'],'Range':'bytes='+byte_range},follow_redirects=False) as response:
            if response.status_code!=206 or response.headers.get('content-range','').split('/')[0]!='bytes '+byte_range:
                raise _p115_error()
            content=bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content)>8*1024*1024:
                    raise _p115_error()
        if len(content)!=int(match[2])-int(match[1])+1:
            raise _p115_error()
        checkpoint()
        return hashlib.sha1(content).hexdigest().upper()


def _gateway_lz4_blocks(data):
    """Decode bounded length-prefixed LZ4 blocks from an upload response."""
    result=bytearray();position=0
    while position+2<=len(data):
        size=int.from_bytes(data[position:position+2],'little');position+=2
        if size==0:
            break
        block=data[position:position+size];position+=size
        if len(block)!=size:
            raise _p115_error()
        output=bytearray();index=0
        def length(value):
            nonlocal index
            if value==15:
                while True:
                    extra=block[index];index+=1;value+=extra
                    if extra!=255:break
            return value
        while index<len(block):
            flag=block[index];index+=1
            count=length(flag>>4)
            if index+count>len(block):raise _p115_error()
            output.extend(block[index:index+count]);index+=count
            if index==len(block):break
            offset=int.from_bytes(block[index:index+2],'little');index+=2
            count=length(flag&15)+4
            if not 0<offset<=len(output) or len(output)+count>1024*1024:raise _p115_error()
            for _ in range(count):output.append(output[-offset])
        result.extend(output)
        if len(result)>1024*1024:raise _p115_error()
    return bytes(result)


class P115PeerMoveAdapter(P115GatewayAdapter):
    """Verified snapshot import, including small-file and non-instant upload."""
    async def ensure_folder(self, *, parent_id, name, checkpoint):
        checkpoint()
        parent_id=_p115_identifier(parent_id or '0')
        adapter=P115OrganizeAdapter(self._cookie,client=self._client)
        existing=await adapter._find_existing_folder_cid(parent_id,name)
        if existing is not None:return existing,False
        result=await adapter._create_folder_detail(parent_id,name)
        checkpoint()
        return result

    async def move_file(self, *, target, parent_id, download, challenge, checkpoint):
        target={**target,'sha1':str(target.get('checksums',{}).get('sha1') or '').upper()}
        if not re.fullmatch('[A-F0-9]{40}',target['sha1']) or target['size_bytes']<=0:raise _p115_error('115 搬家需要有效的文件大小和 SHA1')
        checkpoint();parent_id=_p115_identifier(parent_id or '0');_p115_name(target['name'])
        rows=await self.browse(parent_id)
        matching=[n for n in rows if not n['is_dir'] and n['name']==target['name']]
        if matching:
            # Repeated execution reconciles the real destination before any mutation.
            info=await self._received_file(parent_id,target,checkpoint)
            return {**info,'mode':'instant_reuse'}
        mode='direct'
        if target['size_bytes']>=1024*1024:
            reply=await self._instant_upload(target,parent_id,checkpoint=checkpoint)
            if reply.get('status')==7:
                signature=await challenge({'algorithm':'sha1','range':str(reply.get('sign_check',''))})
                if not re.fullmatch('[A-Fa-f0-9]{40}',signature):raise _p115_error()
                reply=await self._instant_upload(target,parent_id,sign_key=str(reply['sign_key']),sign_val=signature.upper(),checkpoint=checkpoint)
                if reply.get('status')!=2:raise _p115_error('秒传二次校验未完成')
                mode='instant_sign'
            elif reply.get('status')==2:mode='instant_reuse'
        if mode=='direct':
            resource=await download();checkpoint()
            await self._upload_source(resource,target,parent_id,checkpoint)
        info=await self._received_file(parent_id,target,checkpoint)
        return {**info,'mode':mode}

    async def _upload_source(self, resource, target, parent_id, checkpoint):
        # Sample-upload wire fields are documented by p115client.upload_file_sample.
        # Keep this protocol inside the installable plugin, never in the host.
        import tempfile
        from urllib.parse import urlsplit
        url=str(resource.get('url',''));parsed=urlsplit(url)
        if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password:raise _p115_error()
        with tempfile.TemporaryFile() as spool:
            digest=hashlib.sha1();size=0
            async with self._client.stream('GET',url,headers=resource.get('headers') or {},follow_redirects=False) as response:
                if response.status_code!=200:raise _p115_error('源文件读取失败')
                async for block in response.aiter_bytes(1024*1024):
                    checkpoint();size+=len(block)
                    if size>target['size_bytes']:raise _p115_error('源文件大小已改变')
                    digest.update(block);await asyncio.to_thread(spool.write,block)
            if size!=target['size_bytes'] or digest.hexdigest().upper()!=target['sha1']:
                raise _p115_error('源文件内容校验失败')
            checkpoint()
            raw=await _p115_request_bytes(self._client,'https://uplb.115.com/3.0/sampleinitupload.php',
                data={'filename':target['name'],'target':'U_1_'+parent_id,'filesize':size},cookie=self._cookie)
            upload=json.loads(raw)
            host=str(upload.get('host',''));destination=urlsplit(host)
            if destination.scheme!='https' or not destination.hostname or not destination.hostname.endswith(('.aliyuncs.com','.115.com')) or destination.username or destination.password:
                raise _p115_error('上传服务器地址无效')
            fields={'name':target['name'],'key':upload['object'],'policy':upload['policy'],
                'OSSAccessKeyId':upload['accessid'],'success_action_status':'200','callback':upload['callback'],'signature':upload['signature']}
            boundary='hms'+hashlib.sha256(raw).hexdigest()[:32]
            prefix=b''.join((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode() for key,value in fields.items())
            filename=target['name'].replace('"','_').replace('\r','_').replace('\n','_')
            prefix+=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
            suffix=f'\r\n--{boundary}--\r\n'.encode()
            spool.seek(0)
            async def content():
                yield prefix
                while block:=await asyncio.to_thread(spool.read,1024*1024):
                    checkpoint();yield block
                yield suffix
            checkpoint()
            async with self._client.stream('POST',host,content=content(),headers={
                'Content-Type':'multipart/form-data; boundary='+boundary,
                'Content-Length':str(len(prefix)+size+len(suffix))},follow_redirects=False) as response:
                if response.status_code!=200:raise _p115_error('文件上传未确认，请重新核实目标目录')
                body=bytearray()
                async for block in response.aiter_bytes():
                    body.extend(block)
                    if len(body)>1024*1024:raise _p115_error()
                receipt=json.loads(body)
                if receipt.get('state') not in (True,1):raise _p115_error('上传回执未确认')
            checkpoint()


class P115PeerFileAdapter(P115GatewayAdapter):
    async def resolve(self, *, node, user_agent, checkpoint):
        return await super().resolve(target={'kind':'pickcode','pickcode':node.get('pickcode','')},
            user_agent=user_agent, temporary=False, duplicate=False, folder_name='', lease_key='',
            record_lease=lambda _:None, sign_range=None, checkpoint=checkpoint, head=True)

    async def challenge(self, *, node, challenge, user_agent, checkpoint):
        if not isinstance(challenge,dict) or challenge.get('algorithm')!='sha1':raise _p115_error('不支持此文件校验方式')
        return await self.range_sha1(pickcode=node.get('pickcode',''), byte_range=challenge.get('range',''),
            user_agent=user_agent, checkpoint=checkpoint)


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


class P115Plugin:
    id = 'p115'
    name = '115网盘'
    kind = 'drive_adapter'
    version = '1.1.2'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('115', 'magnet', 'ed2k')
    capabilities = (
        'drive_read',
        'drive_index',
        'drive_login',
        'link_recognition',
        'linked_share_read',
        'owned_file_resource',
        'peer_files', 'peer_move', 'resource_actions', 'task_queue',
    )
    config_fields = ()
    login_apps = _LOGIN_APPS
    share_playback_account_mode_key = 'p115.share.account.chrome'
    share_playback_current_mode_key = 'p115.share.current.chrome'

    def __init__(self, config=None):
        self.config = config or {}

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _rec_recognize_p115_share_link(url, access_codes)

    @staticmethod
    def recognize_magnet_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _rec_recognize_magnet(url, access_codes)

    @staticmethod
    def recognize_ed2k_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _rec_recognize_ed2k(url, access_codes)

    @staticmethod
    def extract_ed2k_spans(text: str) -> tuple[tuple[int, int], ...]:
        return _rec_ed2k_spans(text)

    @staticmethod
    def share_read_adapter():
        return P115ShareReader()

    @staticmethod
    def share_scan_adapter(read_budget):
        return P115ShareReader(read_budget=read_budget)

    @staticmethod
    def share_playback_adapter():
        return P115SharePlaybackAdapter()

    @staticmethod
    def registered_share_playback_adapter():
        return P115CurrentSharePlaybackAdapter()

    @staticmethod
    def file_resource_adapter(cookie):
        return P115FileResourceAdapter(cookie)

    @staticmethod
    def companion_adapter(cookie):
        return P115CompanionAdapter(cookie)

    @staticmethod
    def playback_adapter(cookie):
        return P115GatewayAdapter(cookie)

    @staticmethod
    def transfer_capabilities():
        return ('file', 'directory', 'share')

    @staticmethod
    def transfer_adapter(cookie):
        return P115TransferAdapter(cookie)

    @staticmethod
    def offline_adapter(cookie):
        return P115OfflineAdapter(cookie)

    @staticmethod
    def task_queue_adapter(cookie):
        return P115OfflineAdapter(cookie)

    @staticmethod
    def cloud_share_adapter(cookie):
        return P115CloudShareAdapter(cookie)

    @staticmethod
    def organize_adapter(cookie):
        return P115OrganizeAdapter(cookie)

    @staticmethod
    def peer_file_adapter(cookie):
        return P115PeerFileAdapter(cookie)

    @staticmethod
    def peer_move_adapter(cookie):
        return P115PeerMoveAdapter(cookie)

    @staticmethod
    def parse_and_normalize_cookie(cookie):
        return parse_and_normalize_p115_cookie(cookie)

    async def verify_cookie(self, cookie: str) -> dict:
        normalized_cookie, parsed_uid = parse_and_normalize_p115_cookie(cookie)
        return await verify_p115_cookie_account(normalized_cookie, parsed_uid)

    def resource_actions(self, resource):
        if resource.get('platform') == '115' and resource.get('resource_kind') == 'share' and (not resource.get('plugin_id') or resource.get('plugin_id') == self.id):
            return [{'action': a, 'drive_type': '115'} for a in ('transfer', 'strm', 'organize')]
        if resource.get('platform') in ('magnet', 'ed2k'):
            actions = [{'action': 'download', 'label': '115 离线下载', 'drive_type': '115', 'requires_directory': True}]
            if resource['platform'] == 'ed2k':
                actions.append({'action': 'strm', 'drive_type': '115'})
            return actions
        return []

    @staticmethod
    def resource_action_adapter(cookie):
        return P115ResourceActionAdapter(cookie)

    def drive_adapters(self):
        return [{'key': '115', 'name': self.name, 'plugin_id': self.id, 'root_id':'0'}]

    def read_adapter(self, cookie):
        return P115ReadAdapter(cookie)

    def index_read_adapter(self, cookie, read_budget):
        """Explicit metered opt-in; ordinary readers are never an index fallback."""
        return P115ReadAdapter(cookie, read_budget=read_budget, include_index_meta=True)

    def index_change_adapter(self, cookie, read_budget):
        return P115IndexChangeAdapter(cookie, read_budget=read_budget, include_index_meta=True)

    def login_adapter(self):
        return P115LoginAdapter()
