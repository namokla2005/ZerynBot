"""Offline Node VM regression tests for shared picker presentation only."""
import pathlib
import shutil
import subprocess
import unittest

SOURCE = pathlib.Path(__file__).resolve().parents[1] / 'dashboard/static/js/main.js'
HARNESS = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
class Target {
  constructor() { this.listeners = {}; }
  addEventListener(type, fn) { (this.listeners[type] ||= new Set()).add(fn); }
  removeEventListener(type, fn) { this.listeners[type]?.delete(fn); }
  fire(type, event = {}) { for (const fn of [...(this.listeners[type] || [])]) fn({type, target:this, preventDefault(){}, ...event}); }
}
const mutations = [];
class Element extends Target {
  constructor(cls = '') {
    super(); this.classes = new Set(cls.split(' ').filter(Boolean)); this.attrs = {};
    this.style = {}; this.children = []; this.parentElement = null; this.isConnected = true;
    this.rect = {left:30, right:230, top:50, bottom:90, width:200, height:40};
    this.classList = { contains:c=>this.classes.has(c), add:c=>this.change(c,true), remove:c=>this.change(c,false), toggle:(c,v)=>this.change(c,v ?? !this.classes.has(c)) };
  }
  change(c,v) { v ? this.classes.add(c):this.classes.delete(c); mutations.push({type:'attributes',attributeName:'class',target:this}); return v; }
  setAttribute(k,v) { this.attrs[k]=String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(el) { this.children.push(el); el.parentElement=this; return el; }
  querySelectorAll(sel) { return this.children.flatMap(c=>[...(c.matches(sel)?[c]:[]), ...c.querySelectorAll(sel)]); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  matches(sel) { if(sel===':popover-open') return !!this.popOpen; return sel.startsWith('.') && this.classes.has(sel.slice(1)); }
  contains(el) { return el===this || this.children.some(c=>c.contains(el)); }
  getBoundingClientRect() { return this.rect; }
  getClientRects() { return this.hidden ? [] : [this.rect]; }
  click() { this.fire('click'); }
  focus() { document.activeElement=this; }
  showPopover() { this.popOpen=true; this.fire('toggle',{newState:'open'}); }
  hidePopover() { this.popOpen=false; this.fire('toggle',{newState:'closed'}); }
}
const document = new Target(); document.documentElement=new Element(); document.body=document.documentElement.appendChild(new Element());
document.readyState='loading'; document.querySelectorAll=s=>document.documentElement.querySelectorAll(s);
const window = new Target(); window.innerWidth=800; window.innerHeight=600; window.visualViewport=new Target();
Object.assign(window.visualViewport,{width:800,height:600,offsetLeft:0,offsetTop:0});
let raf = new Map(), seq=0, observers=[], resizeObservers=[];
class MutationObserver { constructor(fn){this.fn=fn;observers.push(this);} observe(target,options){this.target=target;this.options=options;} disconnect(){this.target=null;} }
class ResizeObserver { constructor(fn){this.fn=fn;this.targets=new Set();resizeObservers.push(this);} observe(el){this.targets.add(el);} disconnect(){this.targets.clear();} unobserve(el){this.targets.delete(el);} }
function flush() {
 for(let i=0;i<20;i++) {
  const records=mutations.splice(0); if(records.length) for(const o of observers) if(o.target) {
   const watched=records.filter(r=>r.type==='childList' ? o.options.childList : o.options.attributes && (!o.options.attributeFilter || o.options.attributeFilter.includes(r.attributeName)));
   if(watched.length) o.fn(watched);
  }
  const frames=[...raf.values()];raf.clear();frames.forEach(fn=>fn());
  if(!mutations.length && !raf.size) return;
 }
 throw Error('controller did not settle');
}
function picker() {
 const wrapper=document.body.appendChild(new Element('custom-select-wrapper'));
 const display=wrapper.appendChild(new Element('custom-select-display'));
 const dropdown=wrapper.appendChild(new Element('custom-select-dropdown'));
 dropdown.rect={left:0,right:200,top:0,bottom:250,width:200,height:250};
 display.addEventListener('click',()=>wrapper.classList.toggle('open'));
 return {wrapper,display,dropdown};
}
const a=picker();
const context={document,window,HTMLElement:Element,MutationObserver,ResizeObserver,
 getComputedStyle:el=>({display:el.hidden?'none':'block',visibility:el.style.visibility || el.parentElement?.style.visibility || (el.hidden?'hidden':'visible')}),
 requestAnimationFrame:fn=>{raf.set(++seq,fn);return seq;},cancelAnimationFrame:id=>raf.delete(id),setTimeout(){},console};
function start(native=true) {
 if(!native) { Element.prototype.showPopover=undefined; Element.prototype.hidePopover=undefined; }
 vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),context);
 document.readyState='interactive';document.fire('DOMContentLoaded');flush();
}
"""


class DropdownControllerTests(unittest.TestCase):
    def run_js(self, script):
        node = shutil.which('node')
        if node is None:
            self.fail('Node is required for offline controller tests')
        result = subprocess.run([node, '-e', HARNESS + script, str(SOURCE)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_native_registration_waits_for_dom_ready_and_preserves_dom(self):
        self.run_js("""
start();
assert.equal(a.dropdown.getAttribute('popover'),'manual');
assert.equal(a.dropdown.parentElement,a.wrapper);
assert.equal(a.display.getAttribute('tabindex'),'0');
assert.equal(a.display.getAttribute('aria-expanded'),'false');
a.display.click();flush();
assert.equal(a.dropdown.popOpen,true);
assert.equal(a.display.getAttribute('aria-expanded'),'true');
a.display.click();flush();assert.equal(a.dropdown.popOpen,false);
""")


    def test_pagehide_cleans_up_and_bfcache_restore_restarts(self):
        self.run_js("""
start();a.display.click();flush();window.fire('resize');
assert.equal(raf.size,1);
window.fire('pagehide',{persisted:true});
assert.equal(raf.size,0);assert.equal(a.dropdown.popOpen,false);
assert.equal(observers.every(o=>!o.target),true);
assert.equal((document.listeners.scroll || new Set()).size,0);
window.fire('pageshow',{persisted:true});
a.display.click();flush();assert.equal(a.dropdown.popOpen,true);
window.visualViewport.width=120;window.visualViewport.height=200;
window.visualViewport.offsetLeft=10;window.visualViewport.offsetTop=20;
window.visualViewport.fire('resize');flush();
assert.equal(a.dropdown.style.width,'104px');assert.equal(a.dropdown.style.left,'18px');
assert.equal(a.dropdown.style.maxHeight,'122px');
const nativeSelect=document.body.appendChild(new Element());
assert.equal(nativeSelect.hasAttribute('popover'),false);
""")

    def test_inline_visibility_change_closes_top_layer_without_geometry_event(self):
        self.run_js("""
start();a.display.click();flush();assert.equal(a.dropdown.popOpen,true);
a.display.style.visibility='hidden';
mutations.push({type:'attributes',attributeName:'style',target:a.display});flush();
assert.equal(a.dropdown.popOpen,false);
assert.equal(a.display.getAttribute('aria-expanded'),'false');
delete a.display.style.visibility;a.display.click();flush();
const observer=observers.find(o=>o.target);
observer.fn([{type:'attributes',attributeName:'style',target:a.dropdown}]);
assert.equal(raf.size,0,'Positioning writes must not schedule another frame');
a.wrapper.style.visibility='hidden';
mutations.push({type:'attributes',attributeName:'style',target:a.wrapper});flush();
assert.equal(a.dropdown.popOpen,false);
""")

    def test_position_lifecycle_keyboard_and_fallback(self):
        self.run_js("""
start();a.display.click();flush();
assert.equal(a.dropdown.style.position,'fixed');
assert.equal(a.dropdown.style.left,'30px');
assert.equal(a.dropdown.style.top,'90px');
assert.equal(a.dropdown.style.width,'200px');
assert.equal(a.dropdown.style.maxHeight,'250px');
assert.equal(raf.size,0);
// Newly inserted widgets are registered and opening one closes the other.
const b=picker();mutations.push({type:'childList',target:document.body});flush();
b.display.click();flush();
assert.equal(a.wrapper.classList.contains('open'),false);
assert.equal(a.dropdown.popOpen,false);assert.equal(b.dropdown.popOpen,true);
b.display.rect={left:750,right:950,top:550,bottom:590,width:200,height:40};
window.fire('resize');window.fire('resize');assert.equal(raf.size,1);flush();
assert.equal(b.dropdown.style.left,'592px');
assert.equal(b.dropdown.style.top,'300px');
assert.equal(b.dropdown.style.maxHeight,'250px');
document.fire('keydown',{key:'Escape',target:b.dropdown});flush();
assert.equal(b.dropdown.popOpen,false);assert.equal(document.activeElement,b.display);
b.display.fire('keydown',{key:'Enter'});flush();assert.equal(b.dropdown.popOpen,true);
b.dropdown.hidePopover();flush();assert.equal(b.wrapper.classList.contains('open'),false);
b.display.fire('keydown',{key:' '});flush();assert.equal(b.dropdown.popOpen,true);
b.display.hidden=true;document.fire('scroll');flush();assert.equal(b.dropdown.popOpen,false);
b.display.hidden=false;b.display.click();flush();
b.display.rect={left:30,right:230,top:-100,bottom:-60,width:200,height:40};
document.fire('scroll');flush();assert.equal(b.dropdown.popOpen,false);
b.display.rect=a.display.rect;b.display.click();flush();
b.wrapper.isConnected=false;mutations.push({type:'childList',target:document.body});flush();
assert.equal(b.dropdown.popOpen,false);
assert.equal(resizeObservers.every(o=>o.targets.size===0),true);
assert.equal(raf.size,0);
""")
        self.run_js("""
start(false);assert.equal(document.documentElement.classList.contains('no-picker-popover'),true);
assert.equal(a.dropdown.hasAttribute('popover'),false);
a.display.click();flush();assert.equal(a.wrapper.classList.contains('open'),true);
assert.equal(a.dropdown.parentElement,a.wrapper);
assert.equal(a.display.getAttribute('aria-expanded'),'true');
""")


if __name__ == '__main__':
    unittest.main()
