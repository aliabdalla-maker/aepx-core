// Run from the product directory with node --test web/scripts/google-return-check.mjs.
import {test} from "node:test";
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import vm from "node:vm";

const mount = "https://api.softwareequality.com/apps/agentic-antivirus";
const host = "https://aav.softwareequality.com";
const callback = "/api/v1/auth/oidc/callback";
const id = "agentic-antivirus-control-plane";
const render = `
import ast, json, pathlib, sys
tree = ast.parse(pathlib.Path("app/routers/auth.py").read_text(encoding="utf8"))
html = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
            and getattr(n.targets[0], "id", "") == "_HANDOFF_HTML")
print(json.dumps([html.format(app_base=json.dumps(base),token='"example"',identity=json.dumps(sys.argv[1]))
                  .split("<script>")[1].split("</script>")[0] for base in sys.argv[2:]]))
`;
const pages = JSON.parse(execFileSync("python", ["-c",render,id,mount,host],
  {cwd:new URL("../../control-plane/",import.meta.url),encoding:"utf8"}));

async function run(base, href, service=id, status=200) {
  const saved = new Map([["bam.token","preserve"],["aav.tenant","old"]]);
  const calls = [], moves = [];
  await vm.runInNewContext(pages[base===mount?0:1], {
    location:{href, replace:u=>moves.push(u)}, document:{body:{}},
    sessionStorage:{setItem:(k,v)=>saved.set(k,v),removeItem:k=>saved.delete(k)},
    fetch:async (url,opts)=>{
      calls.push([url,opts.redirect]);
      return new Response('{"id":"user","tenants":[]}',{status,headers:{"X-Application-Identity":service}});
    }
  });
  assert.equal(saved.get("bam.token"),"preserve");
  assert.equal(saved.has("aav.tenant"),false);
  return {calls,moves,token:saved.get("aav.token")};
}
for (const base of [mount,host]) {
  test("stay inside "+base,async()=>{
    assert.deepEqual(await run(base,base+callback),{
      calls:[[base+"/api/v1/auth/me","error"]],moves:[base+"/"],token:"example"});
  });
  for (const [who,code] of [["bam",200],["",200],[id,401],[id,302]]) {
    test("reject "+base+" "+who+" "+code,async()=>{
      const result=await run(base,base+callback,who,code);
      assert.equal(result.token,undefined);
      assert.deepEqual(result.moves,[]);
    });
  }
}
for (const href of [new URL(mount).origin+callback,host+callback,mount+callback+"?next=/",mount+callback+"#bam"]) {
  test("no bearer request from "+href,async()=>{
    assert.deepEqual(await run(mount,href),{calls:[],moves:[],token:undefined});
  });
}
