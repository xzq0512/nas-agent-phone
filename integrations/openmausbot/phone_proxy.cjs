const fs=require('fs');
const c=JSON.parse(fs.readFileSync('/data/.nas-ops-vault/phone_credential.json','utf8'));
process.env.OMB_REMOTE_MCP_SERVER=JSON.stringify({type:'http',url:c.url,headers:c.headers});
import('/usr/local/lib/node_modules/openmausbot/dist-server/mcp-remote-proxy.js').catch(()=>{console.error('NAS phone MCP proxy startup failed');process.exitCode=1});
