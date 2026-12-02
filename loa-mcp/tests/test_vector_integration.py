"""Real daemon + real local embeddings in disposable storage; no source data leaves host."""
import hashlib
import json
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
import pytest
from loa.core import digest
from loa import vector


def test_qdrant_readonly_local_embedding_lineage(policy,tmp_path,monkeypatch):
    from qdrant_client import QdrantClient,models
    from qdrant_client.http.exceptions import UnexpectedResponse
    vendor=Path(os.environ.get('LOA_TEST_VENDOR', str(Path(__file__).parents[1]/'vendor')))
    full=secrets.token_urlsafe(32);read=secrets.token_urlsafe(32)
    with socket.socket() as probe:probe.bind(('127.0.0.1',0));port=probe.getsockname()[1]
    config=tmp_path/'qdrant.yaml'
    config.write_text(f'storage:\n  storage_path: {tmp_path}/storage\n  snapshots_path: {tmp_path}/snapshots\nservice:\n  host: 127.0.0.1\n  http_port: {port}\n  grpc_port: null\n  api_key: {full}\n  read_only_api_key: {read}\ntelemetry_disabled: true\n')
    stdout=open(tmp_path/'qdrant.log','w')
    process=subprocess.Popen([str(vendor/'qdrant'),'--config-path',str(config)],cwd=tmp_path,stdout=stdout,stderr=subprocess.STDOUT)
    fullfile=tmp_path/'full.key';fullfile.write_text(full)
    readfile=tmp_path/'read.key';readfile.write_text(read)
    c=policy.data['vector'];c.update(enabled=True,url=f'http://127.0.0.1:{port}',model_path=str(vendor/'embedding-cache'),model_revision=digest(json.loads((vendor/'embedding-manifest.json').read_text())),readonly_key_file=str(readfile))
    admin=QdrantClient(url=c['url'],api_key=full,check_compatibility=False)
    readonly=QdrantClient(url=c['url'],api_key=read,check_compatibility=False)
    # Mount checks have separate negative and deployment tests. This fixture uses
    # disposable storage, never pretends its tmpdir is the production volume.
    monkeypatch.setattr(vector,'check_mount',lambda config:None)
    try:
        for _ in range(100):
            try:admin.get_collections();break
            except Exception:time.sleep(.05)
        result=vector.ingest(policy,str(fullfile))
        assert result['indexed_sources']==1
        result=vector.search(policy,'hello world','trusted_documents')
        assert len(result['results'])==1
        assert result['results'][0]['source']=='docs:hello.txt'
        with pytest.raises(UnexpectedResponse):readonly.create_collection('forbidden',vectors_config=models.VectorParams(size=384,distance=models.Distance.COSINE))
        with pytest.raises(UnexpectedResponse):readonly.upsert('trusted_documents',points=[models.PointStruct(id=1,vector=[0.0]*384,payload={})])
        with pytest.raises(UnexpectedResponse):readonly.delete_collection('trusted_documents')
        root=Path(policy.data['roots']['docs']);(root/'hello.txt').write_text('An updated operational procedure.\n')
        assert vector.ingest(policy,str(fullfile))['indexed_sources']==1
        points=admin.scroll('trusted_documents')[0]
        assert len(points)==1 and points[0].payload['text'].startswith('An updated')
        (root/'hello.txt').unlink();vector.ingest(policy,str(fullfile));assert admin.count('trusted_documents').count==0
    finally:
        admin.close();readonly.close();process.terminate();process.wait(timeout=10);stdout.close();vector._model=None
