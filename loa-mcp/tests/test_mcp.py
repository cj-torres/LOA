import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_stdio_contract(policy,tmp_path):
    (Path(policy.data['roots']['docs'])/'quoted.txt').write_text(chr(34)*30000)
    sock=str(tmp_path/'control.sock');state=str(tmp_path/'control')
    control=subprocess.Popen([sys.executable,'-m','loa','--policy',str(policy.path),'control','--state',state,'--socket',sock,'--allowed-uid',str(os.getuid())],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            if Path(sock).exists():break
            if control.poll() is not None:raise AssertionError(control.stderr.read().decode())
            time.sleep(.02)
        async def check():
            params=StdioServerParameters(command=sys.executable,args=['-m','loa','--policy',str(policy.path),'serve','--control',sock],env={'PYTHONPATH':str(Path(__file__).parents[1]),'PATH':'/usr/bin:/bin'})
            async with stdio_client(params) as (r,w):
                async with ClientSession(r,w) as session:
                    await session.initialize()
                    names={t.name for t in (await session.list_tools()).tools}
                    assert {'cpu_status','read_text','request_file_edit'}<=names
                    assert not any(x in names for x in ['approve','execute','shell','write_file','qdrant-store'])
                    result=await session.call_tool('read_text',{'root':'docs','path':'hello.txt'})
                    assert result.structuredContent['ok']
                    assert 'hello' in result.structuredContent['data']['text']
                    result=await session.call_tool('read_text',{'root':'docs','path':'../../etc/passwd'})
                    assert result.isError and not result.structuredContent['ok']
                    result=await session.call_tool('cpu_status',{'command':'id'})
                    assert result.structuredContent['error']['code']=='INVALID_ARGUMENT'
                    result=await session.call_tool('system_summary',{})
                    assert result.structuredContent['ok']
                    result=await session.call_tool('read_text',{'root':'docs','path':'quoted.txt'})
                    assert result.structuredContent['truncated']
                    assert len(result.model_dump_json().encode())<policy.limits['output_bytes']
                    control.terminate();control.wait(timeout=3)
                    result=await session.call_tool('read_text',{'root':'docs','path':'hello.txt'})
                    assert result.isError and result.structuredContent['error']['code']=='CONTROL_UNAVAILABLE'
        asyncio.run(check())
    finally:
        if control.poll() is None:control.terminate();control.wait(timeout=3)
        control.stderr.close()
