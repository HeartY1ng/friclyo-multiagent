"""在已有 Node 测试环境重放画布事件，检查几何位置和原生事件的边界。"""
import unittest

from regression_support import run_js


class CanvasTests(unittest.TestCase):
    def test_controls_gestures_pan_and_restore(self):
        # 提供视口的尺寸与滚动坐标，运行页面原函数；真实触控板和排版另由宿主实看。
        result = run_js('画布缩放与平移', r'''
const view = $('viewport'), board = $('canvas'), tools = $('zoom-tools');
const events = new Map();
for (const target of [document,window,view,$('zoom-out'),$('zoom-in'),$('zoom-fit'),$('zoom-reset')]) {
  events.set(target, {});
  target.addEventListener = (type, fn) => { events.get(target)[type] = fn; };
}
function event(target, type, values={}) {
  const ev = {target:{closest:()=>null}, prevented:false, preventDefault(){this.prevented=true;}, ...values};
  events.get(target)[type](ev);
  return ev;
}
// 模拟浏览器按内容加实际内边距计算滚动上限，滚轮到头与脚本平移都受此范围限制。
const props={};
const padding=key=>parseFloat(props[key]||0);
Object.assign(view, {clientWidth:1000,clientHeight:600,scrollLeft:0,scrollTop:0,
  scrollTo(x,y){
    const r=board.getBoundingClientRect();
    this.scrollLeft=Math.max(0,Math.min(x,r.width+2*padding('--pad-x')-this.clientWidth));
    this.scrollTop=Math.max(0,Math.min(y,r.height+2*padding('--pad-y')-this.clientHeight));
  }, setPointerCapture(id){this.pointer=id;},
  hasPointerCapture(id){return this.pointer===id;},releasePointerCapture(){this.pointer=null;}});
Object.assign(board, {get offsetWidth(){return view.clientWidth;},offsetHeight:1800,style:{},getBoundingClientRect(){
  return {left:padding('--pad-x')-view.scrollLeft,top:padding('--pad-y')-view.scrollTop,
    width:parseFloat(props['--board-width'])*this.style.zoom,height:this.offsetHeight*this.style.zoom};
}});
tools.offsetHeight=36;
$('world').style={setProperty(key,value){props[key]=value;}};
let state=JSON.stringify({scale:2,x:180,y:700});
localStorage.getItem=()=>state;
localStorage.setItem=(k,v)=>{state=v;};
initCanvas();
restoreCanvasAfterData();
assert.equal(board.style.zoom,2);
assert.deepEqual([view.scrollLeft,view.scrollTop],[180,700]);

// 鼠标所在内容点在缩放前后重合；普通滚轮不被拦截。
const point=()=>[(330-board.getBoundingClientRect().left)/board.style.zoom,
                  (210-board.getBoundingClientRect().top)/board.style.zoom];
const before=point();
assert(!event(view,'wheel',{deltaY:50}).prevented);
assert(event(view,'wheel',{ctrlKey:true,deltaY:-1000,clientX:330,clientY:210}).prevented);
assert.equal(board.style.zoom,4);
assert.deepEqual(point(),before);
assert($('zoom-in').disabled);
event(view,'wheel',{metaKey:true,deltaY:1000,clientX:330,clientY:210});
assert.equal(board.style.zoom,0.25);
assert.deepEqual(point(),before);
assert($('zoom-out').disabled);

// 普通点击仍由原委托处理。拖动只响应捕获的指针，并把结束位置写回本地。
assert(!event(view,'pointerdown',{button:0,pointerId:2}).prevented);
event(document,'keydown',{code:'Space'});
const oldLeft=view.scrollLeft, oldTop=view.scrollTop;
assert(event(view,'pointerdown',{button:0,pointerId:2,clientX:200,clientY:120}).prevented);
event(view,'pointermove',{pointerId:2,clientX:120,clientY:80});
event(view,'pointerup',{pointerId:2});
event(document,'keyup',{code:'Space'});
assert.deepEqual([view.scrollLeft,view.scrollTop],[oldLeft+80,oldTop+40]);
assert.equal(JSON.parse(state).x,view.scrollLeft-padding('--pad-x'));
assert.equal(JSON.parse(state).y,view.scrollTop-padding('--pad-y'));
assert(event(view,'pointerdown',{button:1,pointerId:3,clientX:12,clientY:34}).prevented);
event(view,'pointercancel',{pointerId:3});
assert.equal(view.pointer,null);
assert(event(view,'auxclick',{detail:1,stopImmediatePropagation(){}}).prevented);
assert(!event(view,'click',{detail:0}).prevented);

// Safari 手势、普通按钮、适应整幅以及快捷键都使用同一组坐标与比例。
event($('zoom-reset'),'click');
event(view,'gesturestart');
event(view,'gesturechange',{scale:1.5,clientX:500,clientY:300});
event(view,'gestureend');
assert.equal(board.style.zoom,1.5);
event($('zoom-in'),'click');
event($('zoom-out'),'click');
assert.equal(board.style.zoom,1.5);
event($('zoom-fit'),'click');
assert.equal(board.style.zoom,0.3);
assert(event(document,'keydown',{metaKey:true,key:'0'}).prevented);
assert.equal($('zoom-value').textContent,'100%');
assert.equal(JSON.parse(state).scale,1);


// 选择框、抽屉内的快捷键仍取消默认动作并复位。
for(const modifier of ['ctrlKey','metaKey']) {
  event($('zoom-in'),'click');
  S.open=modifier==='metaKey'?{}:null;
  assert(event(document,'keydown',{[modifier]:true,key:'0',target:{closest:()=>true}}).prevented);
  assert.equal(board.style.zoom,1);
}
S.open=null;

// 从 800 到 1440 恢复旧的负偏移，在当前宽度填满视口时应当贴左且可访问右边缘。
view.clientWidth=800;
state=JSON.stringify({scale:1,x:-416,y:99999});
initCanvas(); restoreCanvasAfterData();
event(window,'resize');
const narrowState=state;
view.clientWidth=1440;
state=narrowState;
initCanvas(); restoreCanvasAfterData();
let r=board.getBoundingClientRect();
assert.equal(r.left,0);
assert.equal(r.left+r.width,view.clientWidth);
assert.equal(r.top+r.height,view.clientHeight);

// 无保存状态首开置于左上；两档极限倍率下的滚动和平移均无法把内容完全移出视口。
state=null;
initCanvas(); restoreCanvasAfterData();
assert.equal(board.style.zoom,1);
assert.deepEqual([view.scrollLeft,view.scrollTop],[0,0]);
for(const dy of [1000,-1000]) {
  event(view,'wheel',{ctrlKey:true,deltaY:dy,clientX:300,clientY:200});
  for(const end of [-1e6,1e6]) {
    view.scrollTo(end,end);
    r=board.getBoundingClientRect();
    assert(r.left<view.clientWidth && r.left+r.width>0 && r.top<view.clientHeight && r.top+r.height>0);
    event(view,'pointerdown',{button:1,pointerId:9,clientX:10,clientY:10});
    event(view,'pointermove',{pointerId:9,clientX:end,clientY:end});
    event(view,'pointerup',{pointerId:9});
    r=board.getBoundingClientRect();
    assert(r.left<view.clientWidth && r.left+r.width>0 && r.top<view.clientHeight && r.top+r.height>0);
  }
}

''')
        self.assertEqual(result.returncode, 0, result.stderr)
