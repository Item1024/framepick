import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright-core";

test("Framepick · 片库、预览、隐私和工具面板", async t => {
  const browser = await chromium.launch({channel:"msedge"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:1600,height:960}});
  page.setDefaultTimeout(4500);
  const errors = [], played = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => { if (m.type()==="error") errors.push(m.text()); });
  const works = Array.from({length:80}, (_,i) => ({
    id:"local:"+i, source:"local", title:"作品 "+(i+1), people:["演员"+i%2],
    files:[{id:i+1,online:true,cover:true,name:"test.mp4",path:"D:/test/test.mp4",size:8640000000,
      height:i%2?2160:1080,duration:7578,favorite:false}]
  }));
  works[3].files.push({...works[3].files[0],id:81});
  works[10].title="一段很长的片名".repeat(12)+"_1234567890123";
  works[10].files[0].cover=false;
  works[10].files[0].online=false;
  const state = {roots:[{id:1,path:"D:/test",count:81,online:true}],count:81,configured:{},hidden:false};
  const cover = "data:image/svg+xml,"+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90"><rect width="160" height="90" fill="teal"/></svg>');
  const routes = {
    state:()=>state,local:({q})=>({works:works.filter(w=>w.title.includes(q || ""))}),
    cover:()=>({url:cover}),resume:()=>({seconds:2640}),
    play:({id})=>{played.push(id);return {}},
    favorite:({id,value})=>{works[id-1].files[0].favorite=value;return {}},
    "posters/privacy":({hidden})=>({hidden:state.hidden=hidden}),
    "health/status":()=>({items:[],today:{},pending:0}),
    "compression/status":()=>({items:[],pending:0,new_counts:{1:0},active:[]}),
    "duplicates/status":()=>({running:false}),"review/list":()=>({pairs:[]}),
    "posters/plan":()=>({covered:0,total:0,eligible:[],repeated:[]})
  };
  await page.route("**/*",async route=>{
    const request=route.request(), path=new URL(request.url()).pathname;
    if(path.startsWith("/api/")){
      assert.equal(request.headers()["x-framepick-client"],"1");
      const response=routes[path.slice(5)];
      if(!response){errors.push(path);return route.abort();}
      return route.fulfill({json:response(request.postDataJSON())});
    }
    const file={"/":"index.html","/app.js":"build/app.js","/style.css":"style.css"}[path];
    if(!file)return route.fulfill({status:204});
    return route.fulfill({body:await readFile("static/"+file),
      contentType:{"html":"text/html","js":"text/javascript","css":"text/css"}[file.split(".").pop()]+"; charset=utf-8",
      headers:{"Content-Security-Policy":"default-src 'self'; object-src 'none'; base-uri 'none'; img-src 'self' data:"}});
  });
  await page.goto("http://127.0.0.1:18081/");
  const visible=selector=>page.locator(selector).first().waitFor();
  await visible(".cover img");
  assert.equal(await page.locator(".card").count(),75);
  assert.equal(await page.locator(".card").nth(3).evaluate(e=>e.offsetTop),await page.locator(".card").first().evaluate(e=>e.offsetTop));
  await page.locator(".cover").nth(5).hover();
  await page.keyboard.press("Space");
  await visible(".preview .resume");
  assert.match(await page.innerText(".preview h2"),/作品 6$/);
  await page.keyboard.press("ArrowRight");
  assert.equal(await page.innerText(".preview h2"),"作品 7");
  await page.click(".preview .save");
  await visible(".preview .save[aria-pressed=true]");
  await page.click('.preview [aria-label="隐藏封面"]');
  await page.waitForFunction(()=>!document.querySelector("img,video"));
  await page.keyboard.press("Escape");
  await visible(".card.selected");
  assert.equal(await page.innerText(".selected .work-title"),"作品 7");
  assert.equal(await page.locator(".card .work").nth(4).evaluate(e=>getComputedStyle(e).opacity),"1");
  await Promise.all([page.waitForResponse(r=>r.url().endsWith("/api/play")),page.keyboard.press("Enter")]);
  assert.deepEqual(played,[7]);
  await page.click("#privacy");
  await visible(".cover img");
  await page.click("#saved");
  await visible(".card");
  assert.equal(await page.locator(".card").count(),1);
  await page.click("#library");
  await visible(".card");
  const offline=page.locator(".card").nth(10);
  assert.equal(await offline.locator(".work-title").textContent(),"一段很长的片名".repeat(12));
  await offline.locator(".cover").click();
  assert.equal(await page.locator(".file-record .primary").isDisabled(),true);
  await page.click("#close-panel");
  await page.locator(".cover").last().focus();
  await page.keyboard.press("ArrowRight");
  assert.equal(await page.innerText(".selected .work-title"),"作品 76");
  await page.keyboard.press("Space");
  await page.keyboard.press("ArrowRight");
  assert.equal(await page.innerText(".preview h2"),"作品 77");
  await page.keyboard.press("Escape");
  assert.equal(await page.innerText(".selected .work-title"),"作品 77");
  await page.locator("aside label").filter({hasText:"4K"}).click();
  assert.equal(await page.locator(".card").count(),40);
  await page.click("#active-filters .chip");
  await page.click("#pagination button");
  assert.equal(await page.locator(".card").count(),80);
  await page.click("#list-mode");
  await visible(".list-view .card");
  await page.locator(".cover").nth(3).click();
  await visible("dialog[open]");
  assert.equal(await page.locator(".file-record").count(),2);
  await page.click("#close-panel");
  await page.click("#poster-mode");
  await visible(".poster-view .card");
  await page.keyboard.press("/");
  await page.keyboard.type("80");
  await page.keyboard.press("Enter");
  await visible(".card");
  assert.equal(await page.locator(".card").count(),1);
  await page.click("#cast");
  await visible(".actor");
  await page.locator(".actor").first().click();
  await visible(".card");
  assert.equal(await page.locator(".card").count(),40);
  for(const id of ["compression","health","duplicates","review","posters","settings-button","add-small"]){
    if(!["settings-button","add-small"].includes(id))await page.click(".tool-menu>button");
    await page.click("#"+id);
    await visible("#panel-content > *");
    await page.waitForFunction(()=>!document.querySelector("#panel-status").textContent);
    await page.click("#close-panel");
  }
  for(const width of [1200,960,720,390]){
    await page.setViewportSize({width,height:720});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),"overflow "+width);
  }
  await page.click("#grid-mode");
  await page.click("#preview");
  await page.keyboard.press("ArrowRight");
  assert.ok(await page.locator('.rail [aria-current="true"]').evaluate(e=>e.getBoundingClientRect().right<=innerWidth));
  await page.keyboard.press("Escape");
  assert.deepEqual(errors,[]);
});
