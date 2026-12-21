import * as T from 'three';
import {OrbitControls} from '/OrbitControls.js';

const $ = id => document.getElementById(id);
const legacySources=new Map([['north','winterspring-north'],['everlook','winterspring-everlook'],['south','winterspring-south'],['overview','winterspring']]);
const canonicalSource=source=>legacySources.get(source)??source;
const area=canonicalSource(new URLSearchParams(location.search).get('region'));
const mapNames={winterspring:'冬泉谷',dustwallow:'尘泥沼泽',tanaris:'塔纳利斯',azshara:'艾萨拉',stranglethorn:'荆棘谷',duskwood:'暮色森林',westfall:'西部荒野','western-plaguelands':'西瘟疫之地',barrens:'贫瘠之地',ashenvale:'灰谷',elwynn:'艾尔文森林',durotar:'杜隆塔尔',stormwind:'暴风城',orgrimmar:'奥格瑞玛'};
const regionMaps=new Map(Object.keys(mapNames).map(map=>[map,map]));
for(const [map,sources] of Object.entries({winterspring:['winterspring-north','winterspring-everlook','winterspring-south'],dustwallow:['brackenwall'],tanaris:['gadgetzan'],azshara:['valormok','bearshead'],stranglethorn:['stranglethorn-north']}))for(const source of sources)regionMaps.set(source,map);
const mapForRegion=region=>regionMaps.get(canonicalSource(region))??null;
const selectedMap=()=>mapForRegion($('region').value);
function readMapStorage(prefix,suffix=''){
    const map=selectedMap(),value=localStorage.getItem(prefix+map+suffix);
    return value??(map==='winterspring'?localStorage.getItem(prefix+'winter'+suffix):null);
}
const route=[];
function updateRouteCheckButton(){const button=$('run');button.hidden=!loadedBounds||!edges.length;button.disabled=button.hidden||checking}
const world = ([x,y,z]) => new T.Vector3(-y-4710,z-660,7440-x);
const worldXYZ = ({x,y,z}) => [7440-z,-4710-x,660+y];
const compactXYZ = xyz => `[${xyz.map(v=>v.toFixed(2)).join(', ')}]`;
const scene = new T.Scene();
scene.background = new T.Color('#223446');
const camera = new T.PerspectiveCamera(48,1,.12,10000);
let renderer;
try { renderer = new T.WebGLRenderer({antialias:true}); }
catch (e) { $('status').textContent = '无法启动 WebGL，请检查浏览器是否启用硬件加速。'; throw e; }
renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
$('view').append(renderer.domElement);
const controls = new OrbitControls(camera,$('view'));
// End rotation and pan immediately when the drag stops.
controls.enableDamping = false;
controls.zoomToCursor = true;
controls.minDistance = .5;
controls.maxDistance = 3500;
controls.maxPolarAngle = Math.PI - .02;
controls.screenSpacePanning = true;
// Use lens zoom overhead or once moving the camera closer reaches the orbit limit.
function usesLensZoom(zoomIn){
    return camera.zoom>1||(zoomIn&&(controls.getPolarAngle()<.12||camera.position.distanceTo(controls.target)<=controls.minDistance+1e-6));
}
$('view').addEventListener('wheel',e=>{
    if(!controls.enabled||!loadedBounds||!e.deltaY)return;
    if(!usesLensZoom(e.deltaY<0))return;
    e.preventDefault();e.stopImmediatePropagation();
    const units=e.deltaMode===1?16:e.deltaMode===2?$('view').clientHeight:1;
    zoomLens(Math.exp(T.MathUtils.clamp(-e.deltaY*units*.002,-.5,.5)),e);
},{capture:true,passive:false});
const minimapCamera=new T.OrthographicCamera(-50,50,50,-50,1,6000);
// World north is scene -Z; fix the map's up vector independently of eye yaw.
minimapCamera.up.set(0,0,-1);
const minimapDirection=new T.Vector3();
function renderMinimap(){
    const overlay=$('eyeMinimap');overlay.hidden=!overview;if(!overview)return;
    const {clientWidth:w,clientHeight:h}=$('view');
    const size=overlay.clientWidth;if(!size||w<size+10||h<size+10)return;
    const left=w-size-10,bottom=h-size-10;
    const {x,y,z}=camera.position;minimapCamera.position.set(x,Math.max(2000,y+1000),z);minimapCamera.lookAt(x,y,z);
    camera.getWorldDirection(minimapDirection);
    $('minimapArrow').style.transform=`rotate(${Math.atan2(minimapDirection.x,-minimapDirection.z)}rad)`;
    renderer.setViewport(left,bottom,size,size);renderer.setScissor(left,bottom,size,size);renderer.setScissorTest(true);
    try{renderer.render(scene,minimapCamera)}finally{renderer.setScissorTest(false);renderer.setViewport(0,0,w,h)}
}
const render = () => {
    updateNearbyMonsters();
    eyeRouteLayer.visible=!!overview;
    draftLayer.visible=!overview;
    try{renderer.render(scene,camera)}finally{draftLayer.visible=true;eyeRouteLayer.visible=false}
    renderMinimap();positionWaypointLabels();updateGpsHud();positionLinkPreview();
};
let frame;
function invalidate(){if(!frame)frame=requestAnimationFrame(()=>{frame=0;if(controls.enabled)controls.update();render()});}
controls.addEventListener('change',invalidate);
new ResizeObserver(()=>{const {clientWidth:w,clientHeight:h}=$('view');if(!(w&&h))return;renderer.setSize(w,h);camera.aspect=w/h;camera.updateProjectionMatrix();invalidate()}).observe($('view'));
let regionCenter=new T.Vector3(), regionSpan=1160;
function resetLens(){camera.zoom=1;camera.updateProjectionMatrix()}
function zoomLens(f,event){
    const next=T.MathUtils.clamp(camera.zoom*f,1,4096);if(next===camera.zoom)return;
    const ray=new T.Raycaster(),plane=new T.Plane(new T.Vector3(0,1,0),-controls.target.y);
    const rect=$('view').getBoundingClientRect();
    const mouse=event&&rect.width&&rect.height?new T.Vector2((event.clientX-rect.left)/rect.width*2-1,1-(event.clientY-rect.top)/rect.height*2):null;
    const anchor=()=>{ray.setFromCamera(mouse,camera);return ray.ray.intersectPlane(plane,new T.Vector3())};
    camera.updateMatrixWorld();const before=mouse?anchor():null;
    camera.zoom=next;camera.updateProjectionMatrix();
    if(before){const after=anchor();if(after){const shift=before.sub(after);camera.position.add(shift);controls.target.add(shift)}}
    invalidate();
}
function view(top=false){resetLens();controls.target.copy(regionCenter);camera.position.copy(regionCenter).add(new T.Vector3(top?0:.3,top?1:.62,top?.00001:.67).multiplyScalar(regionSpan));controls.update();invalidate()}
$('reset').onclick=()=>view(true);
$('fit').disabled=!route.length;
$('fit').onclick=()=>{resetLens();const box=new T.Box3().setFromPoints(route.map(world));box.getCenter(controls.target);const d=Math.max(40,box.getSize(new T.Vector3()).length());camera.position.copy(controls.target).add(new T.Vector3(.35,.75,.8).multiplyScalar(d));controls.update();invalidate()};
function zoom(f){if(usesLensZoom(f<1)){zoomLens(1/f);return}camera.position.sub(controls.target).multiplyScalar(f).clampLength(controls.minDistance,controls.maxDistance).add(controls.target);controls.update();invalidate()}
$('closer').onclick=()=>zoom(.8);$('farther').onclick=()=>zoom(1.25);view();
scene.add(new T.HemisphereLight(0xffffff,0x79879a,2));
const sun=new T.DirectionalLight(0xffffff,1.8);sun.position.set(-400,900,300);scene.add(sun);

function geometry(positions,indices){const g=new T.BufferGeometry();g.setAttribute('position',new T.Float32BufferAttribute(positions,3));g.setIndex(indices);g.computeVertexNormals();return g}
const terrainGroup=new T.Group();scene.add(terrainGroup);
$('terrain').onchange=()=>{terrainGroup.visible=$('terrain').checked;invalidate()};
const overlayGroup=new T.Group();scene.add(overlayGroup);
let overlayGrid=null, overlayRevision=0, overlayImage=null, overlayClicks=[];
const defaultOverlays={winterspring:{src:'/winterspring-map.png',a:[6908.895,-4808.52,266,197],b:[7626.088,-4296.3726,157,64]}};
function clearOverlay(){overlayRevision++;overlayGrid=null;for(const mesh of overlayGroup.children)mesh.material.map.dispose();unload(overlayGroup)}
function overlayProjection({a,b}){
    const sx=(a[1]-b[1])/(b[2]-a[2]),sy=(a[0]-b[0])/(b[3]-a[3]);
    if(!Number.isFinite(sx)||!Number.isFinite(sy)||sx<=0||sy<=0)throw Error('A/B 需在两轴都分开，且底图必须北向上');
    return {sx,sy,east:-a[1]-sx*a[2],north:a[0]+sy*a[3]};
}
function refreshOverlay(){
    const rev=++overlayRevision,grid=overlayGrid;
    for(const mesh of overlayGroup.children)mesh.material.map.dispose();unload(overlayGroup);
    if(!$('mapTexture').checked||!grid||!selectedMap()){invalidate();return}
    let config;try{config=JSON.parse(readMapStorage('route-overlay:')||'null')}catch{}
    config??=defaultOverlays[selectedMap()];
    if(!config){$('overlayStatus').textContent='该地图还没有配准底图，请上传截图。';invalidate();return}
    const image=new Image();
    image.onload=()=>{if(rev!==overlayRevision)return;try{
        const {sx,sy,east,north}=overlayProjection(config),{x,y,step,rows}=grid;
        const dx=(rows.length-1)*step,dy=(rows[0].length-1)*step;
        const canvas=document.createElement('canvas');canvas.width=canvas.height=2048;
        // Texture coordinates: screen right = world -Y; screen down = world -X.
        canvas.getContext('2d').drawImage(image,(east+y+dy)/dy*canvas.width,(x+dx-north)/dx*canvas.height,image.width*sx/dy*canvas.width,image.height*sy/dx*canvas.height);
        const g=terrainGroup.children[0].geometry.clone(),uv=[],positions=g.getAttribute('position');
        for(let i=0;i<positions.count;i++){
            const [wx,wy]=worldXYZ({x:positions.getX(i),y:positions.getY(i),z:positions.getZ(i)});
            uv.push(1-(wy-y)/dy,(wx-x)/dx);
        }
        g.setAttribute('uv',new T.Float32BufferAttribute(uv,2));
        const map=new T.CanvasTexture(canvas);map.colorSpace=T.SRGBColorSpace;
        const mesh=new T.Mesh(g,new T.MeshBasicMaterial({map,transparent:true,opacity:.6,depthWrite:false,polygonOffset:true,polygonOffsetFactor:-2,polygonOffsetUnits:-2,side:T.DoubleSide}));
        overlayGroup.add(mesh);overlayGroup.visible=$('terrain').checked;$('overlayStatus').textContent=config===defaultWinterOverlay?'已叠加已校准的冬泉谷局部底图。':'已叠加本地图校准底图。';invalidate();
    }catch(e){$('overlayStatus').textContent=e.message}};
    image.onerror=()=>{if(rev===overlayRevision)$('overlayStatus').textContent='底图读取失败'};image.src=config.src;
}
$('mapTexture').onchange=refreshOverlay;
$('terrain').onchange=()=>{overlayGroup.visible=terrainGroup.visible=$('terrain').checked;invalidate()};
$('overlayFile').onchange=()=>{const file=$('overlayFile').files[0];if(!file)return;const reader=new FileReader();reader.onload=()=>{overlayImage=reader.result;overlayClicks=[];const p=$('overlayPreview');p.src=overlayImage;p.hidden=false;$('overlayStatus').textContent='依次点击 A、B。'};reader.readAsDataURL(file)};
$('overlayPreview').onclick=e=>{const p=e.currentTarget,r=p.getBoundingClientRect();if(!p.naturalWidth)return;if(overlayClicks.length===2)overlayClicks=[];overlayClicks.push([(e.clientX-r.left)*p.naturalWidth/r.width,(e.clientY-r.top)*p.naturalHeight/r.height]);$('overlayStatus').textContent=overlayClicks.map((v,i)=>`${'AB'[i]} 像素 ${v.map(Math.round).join(',')}`).join(' · ')};
$('applyOverlay').onclick=()=>{try{
    if(!selectedMap()||!overlayImage||overlayClicks.length!==2)throw Error('请选择地图并上传底图，点击两个校准点');
    const parse=id=>{const parts=$(id).value.trim().split(/[,，\s]+/);if(parts.length!==2||!parts.every(s=>s.length&&Number.isFinite(Number(s))))throw Error('请输入两个有效的世界 X,Y 坐标');return parts.map(Number)};
    const config={src:overlayImage,a:[...parse('overlayA'),...overlayClicks[0]],b:[...parse('overlayB'),...overlayClicks[1]]};overlayProjection(config);localStorage.setItem('route-overlay:'+selectedMap(),JSON.stringify(config));$('mapTexture').checked=true;refreshOverlay();
}catch(e){$('overlayStatus').textContent=`校准未保存：${e.message}`}};
function terrainColor(slope,wet){return wet?'#3c789c':slope>50?'#87503a':slope>=30?'#d8bb79':'#a9c79b'}
function terrainMesh({x,y,step,rows,cells}){
    overlayGrid={x,y,step,rows,cells};
    const pos=[],ids=[],cellValues=[],n=rows[0].length;
    rows.forEach((row,i)=>row.forEach((p,j)=>{
        pos.push(...world([x+i*step,y+j*step,p?.[0]??660]).toArray());
        const cell=cells[i]?.[j];
        if(cell){const a=i*n+j,b=a+n;ids.push(a,b,a+1,a+1,b,b+1);cellValues.push(cell)}
    }));
    // The midpoint color of each shared edge depends only on the two cells sharing it.
    const indexed=geometry(pos,ids);
    const g=indexed.toNonIndexed();indexed.dispose();
    const cellColors=new Float32Array(ids.length*3),cellUVs=new Float32Array(ids.length*2),color=new T.Color(),mixed=new T.Color();
    const edgeNames=['West','East','North','South'];
    const edgeColors=edgeNames.map(()=>new Float32Array(ids.length*3));
    const cornerNames=['00','10','01','11'];
    const cornerColors=cornerNames.map(()=>new Float32Array(ids.length*3));
    const neighborColor=new T.Color();
    const corners=[[0,0],[1,0],[0,1],[0,1],[1,0],[1,1]];
    cellValues.forEach(([slope,wet],i)=>{
        color.set(terrainColor(slope,wet));
        const origin=ids[i*6],r=Math.floor(origin/n),c=origin%n;
        const neighbors=[cells[r-1]?.[c],cells[r+1]?.[c],cells[r]?.[c-1],cells[r]?.[c+1]];
        neighbors.forEach((neighbor,k)=>{
            if(neighbor)mixed.set(terrainColor(...neighbor)).lerp(color,.5);
            else mixed.copy(color);
            for(let j=0;j<6;j++)mixed.toArray(edgeColors[k],(i*6+j)*3);
        });
        for(let k=0;k<4;k++){
            const u=k%2,v=Math.floor(k/2);let count=0;mixed.setRGB(0,0,0);
            for(const ri of [r+u-1,r+u])for(const ci of [c+v-1,c+v]){
                const neighbor=cells[ri]?.[ci];if(!neighbor)continue;
                neighborColor.set(terrainColor(...neighbor));
                mixed.r+=neighborColor.r;mixed.g+=neighborColor.g;mixed.b+=neighborColor.b;count++;
            }
            mixed.multiplyScalar(1/count);
            for(let j=0;j<6;j++)mixed.toArray(cornerColors[k],(i*6+j)*3);
        }
        for(let j=i*6;j<i*6+6;j++){
            color.toArray(cellColors,j*3);cellUVs.set(corners[j%6],j*2);
        }
    });
    edgeNames.forEach((name,i)=>g.setAttribute('terrainEdge'+name,new T.BufferAttribute(edgeColors[i],3)));
    cornerNames.forEach((name,i)=>g.setAttribute('terrainCorner'+name,new T.BufferAttribute(cornerColors[i],3)));
    g.setAttribute('terrainCellColor',new T.BufferAttribute(cellColors,3));
    g.setAttribute('terrainCellUV',new T.BufferAttribute(cellUVs,2));
    const material=new T.MeshLambertMaterial({side:T.DoubleSide});
    material.onBeforeCompile=shader=>{
        const fields=[...edgeNames.map(n=>'Edge'+n),...cornerNames.map(n=>'Corner'+n)];
        const varyings='varying vec3 vTerrainCellColor;\nvarying vec2 vTerrainCellUV;\n'+fields.map(n=>`varying vec3 vTerrain${n};\n`).join('');
        const attributes=fields.map(n=>`attribute vec3 terrain${n};\n`).join('');
        const assign=fields.map(n=>`vTerrain${n}=terrain${n};\n`).join('');
        shader.vertexShader=varyings+attributes+'attribute vec3 terrainCellColor;\nattribute vec2 terrainCellUV;\n'+shader.vertexShader.replace('#include <color_vertex>', '#include <color_vertex>\nvTerrainCellColor=terrainCellColor;\nvTerrainCellUV=terrainCellUV;\n'+assign);
        shader.fragmentShader=varyings+shader.fragmentShader.replace('#include <color_fragment>', `
            bool east=vTerrainCellUV.x>0.5;
            bool south=vTerrainCellUV.y>0.5;
            vec2 dist=min(vTerrainCellUV,1.0-vTerrainCellUV);
            vec2 blend=1.0-smoothstep(vec2(0.0),vec2(0.30),dist);
            vec3 xEdge=east?vTerrainEdgeEast:vTerrainEdgeWest;
            vec3 yEdge=south?vTerrainEdgeSouth:vTerrainEdgeNorth;
            vec3 corner=south?(east?vTerrainCorner11:vTerrainCorner01):(east?vTerrainCorner10:vTerrainCorner00);
            diffuseColor.rgb*=mix(mix(vTerrainCellColor,xEdge,blend.x),mix(yEdge,corner,blend.x),blend.y);
        `);
    };
    const mesh=new T.Mesh(g,material);
    mesh.userData.cells=cellValues;terrainGroup.add(mesh);
}

const modelGroup=new T.Group();scene.add(modelGroup);
let landing=false, overview=null, loadedBounds=null, press=null;
let collisionReady=false;
let gpsPointer=null, lastGpsRay=-Infinity, gpsTimer;
const gpsHud=$('gpsHud'), gpsRay=new T.Raycaster();
function surfaceAt(clientX,clientY,inspect=false){
    const r=renderer.domElement.getBoundingClientRect();
    if(!r.width||!r.height)return;
    gpsRay.setFromCamera(new T.Vector2((clientX-r.left)/r.width*2-1,1-(clientY-r.top)/r.height*2),camera);
    return gpsRay.intersectObjects([terrainGroup,modelGroup].filter(g=>g.visible),true).find(h=>h.face&&(inspect||isSelectableSurface(h)));
}
function surfaceUp(hit){return hit.face.normal.clone().transformDirection(hit.object.isInstancedMesh?instanceMatrix(hit):hit.object.matrixWorld).y}
function isSelectableSurface(hit){return surfaceUp(hit)>.45}
const eyeGroundRay=new T.Raycaster(undefined,new T.Vector3(0,-1,0));
function eyeGroundPoint(){
    if(!loadedBounds||!collisionReady)return null;
    eyeGroundRay.ray.origin.copy(camera.position);
    // Visibility toggles only affect display, not what can catch a vertical drop.
    terrainGroup.updateMatrixWorld(true);modelGroup.updateMatrixWorld(true);
    const hit=eyeGroundRay.intersectObjects([terrainGroup,modelGroup],true).find(h=>h.face&&surfaceUp(h)>1e-6);
    return hit?worldXYZ(hit.point):null;
}
const cellSlopeText=cell=>cell?`\n地形格平均坡度 ${cell[0].toFixed(1)}°${cell[1]?' · 水域':''}`:'';
function updateGpsHud(){
    if(overview){const p=worldXYZ(camera.position);gpsHud.hidden=false;gpsHud.style.left='10px';gpsHud.style.top='10px';
        const grid=overlayGrid,cell=grid?.cells[Math.floor((p[0]-grid.x)/grid.step)]?.[Math.floor((p[1]-grid.y)/grid.step)];
        gpsHud.textContent=`镜头 GPS ${compactXYZ(p)}\n脚位参考 ${compactXYZ([p[0],p[1],p[2]-1.7])}${cellSlopeText(cell)}`;return}
    if(!landing||!gpsPointer||!loadedBounds){gpsHud.hidden=true;return}
    const now=performance.now(), wait=60-(now-lastGpsRay);
    if(wait>0){if(!gpsTimer)gpsTimer=setTimeout(()=>{gpsTimer=null;invalidate()},wait);return}
    lastGpsRay=now;
    const r=renderer.domElement.getBoundingClientRect(),[x,y]=gpsPointer;
    const hit=surfaceAt(x,y,true);gpsHud.hidden=false;
    const cell=hit?.object.userData.cells?.[Math.floor(hit.faceIndex/2)];
    gpsHud.textContent=hit?`${isSelectableSurface(hit)?'落点':'表面（不可选）'} GPS ${compactXYZ(worldXYZ(hit.point))}${cellSlopeText(cell)}`:'未命中表面';
    gpsHud.style.left=`${Math.max(0,Math.min(x-r.left+14,r.width-gpsHud.offsetWidth-4))}px`;
    gpsHud.style.top=`${Math.max(0,Math.min(y-r.top+14,r.height-gpsHud.offsetHeight-4))}px`;
}
renderer.domElement.addEventListener('pointermove',e=>{if(landing&&!overview){gpsPointer=[e.clientX,e.clientY];invalidate()}});
renderer.domElement.addEventListener('pointerleave',()=>{gpsPointer=null;if(!overview)gpsHud.hidden=true});
$('view').addEventListener('pointerdown',e=>{if(e.button===0)press=[e.clientX,e.clientY]},true);
const keys=new Set();let eyeFrame=0,lastTime=0;
let eyeSpeed=24;
const movementKeys=['KeyW','KeyA','KeyS','KeyD','KeyQ','KeyE','Space','ShiftLeft','ShiftRight'];
const eyeAngles=new T.Euler(0,0,0,'YXZ'),eyeRight=new T.Vector3(),eyeForward=new T.Vector3(),axisUp=new T.Vector3(0,1,0);
let lookPointer=null, lookPending=false, queuedEyeMenu=null;
function rotateEye(yaw,pitch=0){eyeAngles.setFromQuaternion(camera.quaternion);eyeAngles.y+=yaw;eyeAngles.x=T.MathUtils.clamp(eyeAngles.x+pitch,-Math.PI/2+.01,Math.PI/2-.01);camera.quaternion.setFromEuler(eyeAngles)}
const lookCanvas=renderer.domElement;
function stopLook(){lookPointer=null;if(document.pointerLockElement===lookCanvas)document.exitPointerLock()}
function flushEyeMenu(){
    if(!queuedEyeMenu||lookPending||document.pointerLockElement===lookCanvas)return;
    const {x,y,target}=queuedEyeMenu;queuedEyeMenu=null;
    if(overview){positionWaypointLabels();openRouteMenu(x,y,target)}
}
function lookFailed(){lookPending=false;if(lookPointer!==null){stopLook();$('navigationHint').textContent='无法锁定鼠标，请重新按住右键尝试。'}flushEyeMenu()}
function beginLook(e){
    if(lookPending||lookPointer!==null)return;
    e.preventDefault();
    lookPointer=e.pointerId;lookPending=true;
    try{lookCanvas.requestPointerLock()?.catch(lookFailed)}catch{lookFailed()}
}
document.addEventListener('pointerlockchange',()=>{
    lookPending=false;
    if(document.pointerLockElement===lookCanvas){if(lookPointer===null||!overview)document.exitPointerLock()}
    else {lookPointer=null;flushEyeMenu()}
});
document.addEventListener('pointerlockerror',()=>{if(lookPending)lookFailed()});
document.addEventListener('mousemove',e=>{
    if(lookPointer===null||document.pointerLockElement!==lookCanvas)return;
    if(!(e.buttons&2)){stopLook();return}
    const p=rightPress;if(!p?.eye)return;
    if(!p.dragged){p.dx+=e.movementX;p.dy+=e.movementY;if(Math.hypot(p.dx,p.dy)<=5)return;p.dragged=true;rotateEye(-p.dx*.002,-p.dy*.002);return}
    rotateEye(-e.movementX*.002,-e.movementY*.002);
});
renderer.domElement.addEventListener('contextmenu',e=>{if(overview)e.preventDefault()});
function eyeHint(){$('navigationHint').textContent=`第一人称：右键短按编辑 / 拖动环视 · WASD 移动 · Q/E 左右转 · 空格上升 / Shift＋空格下降 · -/= 调速（${eyeSpeed} 码/秒） · Esc 返回地图。`}
function walk(time){if(!overview)return;const dt=Math.min(.05,Math.max(0,(time-lastTime)/1000));lastTime=time;
    const axis=(plus,minus)=>Number(keys.has(plus))-Number(keys.has(minus));
    const f=axis('KeyW','KeyS'),r=axis('KeyD','KeyA'),y=keys.has('Space')?(keys.has('ShiftLeft')||keys.has('ShiftRight')?-1:1):0;
    const yaw=axis('KeyQ','KeyE');if(yaw)rotateEye(yaw*dt*1.6);
    const step=dt*eyeSpeed/Math.max(1,Math.hypot(f,r,y));
    eyeRight.set(1,0,0).applyQuaternion(camera.quaternion);eyeRight.y=0;eyeRight.normalize();eyeForward.crossVectors(axisUp,eyeRight);
    camera.position.addScaledVector(eyeForward,step*f).addScaledVector(eyeRight,step*r);camera.position.y+=step*y;
    if(recording)sampleTrack(time);render();eyeFrame=requestAnimationFrame(walk);
}
function exitEye(){if(!overview)return;if(recording)finishEyeTrack();const old=overview;overview=null;stopLook();keys.clear();cancelAnimationFrame(eyeFrame);camera.position.copy(old.position);camera.zoom=old.zoom;camera.updateProjectionMatrix();controls.target.copy(old.target);controls.enabled=true;controls.update();$('exitEye').hidden=$('eyeTools').hidden=true;for(const id of ['land','reset','fit','closer','farther','continent','zone','region','goGps'])$(id).disabled=id==='fit'&&!route.length;$('navigationHint').textContent='已返回地图预览。';invalidate()}
$('exitEye').onclick=exitEye;
function markEye(){if(!overview||checking)return;const point=eyeGroundPoint();if(!point){$('recordStatus').textContent=collisionReady?'正下方没有可落脚的表面，未打点。':'碰撞数据尚未就绪，未打点。';return}addWaypoint(point);$('recordStatus').textContent=`已记录贴地点 #${route.length}`}
function finishEyeTrack(){stopTrack();$('eyeRecord').textContent='开始录制 (R)'}
function toggleEyeTrack(){if(!overview||checking)return;if(recording){finishEyeTrack();return}startTrack();$('eyeRecord').textContent='停止录制 (R)'}
$('eyeMark').onclick=markEye;$('eyeRecord').onclick=toggleEyeTrack;
document.addEventListener('keydown',e=>{if(!overview)return;if(e.code==='Escape'){if(lookPointer!==null||lookPending||document.pointerLockElement===lookCanvas){rightPress=queuedEyeMenu=null;stopLook()}else if(waypointDrag)finishWaypointDrag();else if(menuLink||!routeMenu.hidden){cancelMenuLink();closeRouteMenu()}else exitEye();e.preventDefault();return}if(e.target?.closest?.('input,select,textarea,[contenteditable]')||e.ctrlKey||e.metaKey||e.altKey)return;
    if(movementKeys.includes(e.code)){keys.add(e.code);if(!e.code.startsWith('Shift'))e.preventDefault()}
    else if(e.code==='Minus'||e.code==='Equal'){if(!e.repeat){eyeSpeed=T.MathUtils.clamp(eyeSpeed+(e.code==='Equal'?6:-6),6,120);eyeHint()}e.preventDefault()}
    else if(!e.repeat&&(e.code==='KeyP'||e.code==='KeyR')){if(e.code==='KeyP')markEye();else toggleEyeTrack();e.preventDefault()}});
document.addEventListener('keyup',e=>keys.delete(e.code));window.addEventListener('blur',()=>{keys.clear();stopLook()});
document.addEventListener('focusin',e=>{if(e.target?.closest?.('input,select,textarea,[contenteditable]'))keys.clear()});
$('land').onclick=()=>{landing=!landing;gpsPointer=null;lastGpsRay=-Infinity;gpsHud.hidden=true;renderer.domElement.style.cursor=landing?'crosshair':'';$('navigationHint').textContent=landing?'点击落点进入第一人称。':''};
$('view').addEventListener('click',e=>{
    if(e.target!==renderer.domElement&&e.target!==$('view'))return;
    if(lookPointer!==null||lookPending||document.pointerLockElement===lookCanvas)return;
    if(!loadedBounds||e.button!==0||!press||Math.hypot(e.clientX-press[0],e.clientY-press[1])>5)return;
    if(overview||!landing){const target=mapTarget(e.clientX,e.clientY,false);if(target.kind==='point')selectWaypoint(target.index);else if(target.kind==='edge')selectEdge(target.index);else {selectWaypoint(-1);clearEdgePick();$('edgeHint').textContent='';invalidate()}return}
    const hit=surfaceAt(e.clientX,e.clientY);
    if(!hit){$('navigationHint').textContent='这处没有命中朝上的表面，请换一个落点。';return}
    overview={position:camera.position.clone(),target:controls.target.clone(),zoom:camera.zoom};resetLens();
    eyeAt(hit.point);landing=false;renderer.domElement.style.cursor='';controls.enabled=false;
    for(const id of ['land','reset','fit','closer','farther','continent','zone','region','goGps'])$(id).disabled=true;
    $('exitEye').hidden=$('eyeTools').hidden=false;eyeHint();lastTime=performance.now();eyeFrame=requestAnimationFrame(walk);
});
function eyeAt(point){const dir=camera.getWorldDirection(new T.Vector3());dir.y=0;if(dir.lengthSq()<.01)dir.set(0,0,-1);dir.normalize();camera.position.copy(point).add(new T.Vector3(0,1.7,0));controls.target.copy(camera.position).addScaledVector(dir,5);controls.update();invalidate()}
$('goGps').onclick=()=>{const fields=$('gps').value.trim().split(/[,，\s]+/),[x,y,z]=fields.map(Number);if(!loadedBounds||fields.length!==3||fields.some(v=>!v)||![x,y,z].every(Number.isFinite)||x<loadedBounds[0]||x>loadedBounds[1]||y<loadedBounds[2]||y>loadedBounds[3]||z< -200||z>1500){$('navigationHint').textContent='请输入当前区域内的世界坐标 X,Y,Z。';return}eyeAt(world([x,y,z]));$('navigationHint').textContent='已跳到坐标上方 1.7 码。'};
function instanceMatrix(hit){const m=new T.Matrix4();hit.object.getMatrixAt(hit.instanceId,m);return m.premultiply(hit.object.matrixWorld)}
$('models').onchange=()=>{modelGroup.visible=$('models').checked;invalidate()};
function collisionMeshes({models,instances}){
    const groups=new Map();for(const p of instances){if(!models[p.name])continue;if(!groups.has(p.name))groups.set(p.name,[]);groups.get(p.name).push(p)}
    const transform = new T.Matrix4().set(0,1,0,0, 0,0,1,0, 1,0,0,0, 0,0,0,1);
    const obj=new T.Object3D();let count=0;
    for(const [name,items] of groups){
        const {vertices,indices}=models[name],g=geometry(vertices,indices);
        const color=/tree|pine|bush/i.test(name)?'#506949':/\.wmo$/i.test(name)?'#c59c76':'#a88a76';
        const mesh=new T.InstancedMesh(g,new T.MeshLambertMaterial({color,side:T.DoubleSide}),items.length);
        items.forEach((p,i)=>{obj.rotation.set(...p.rot,'ZYX');obj.scale.setScalar(p.scale);obj.position.set(0,0,0);obj.updateMatrix();const m=obj.matrix.clone().premultiply(transform);m.setPosition(world(p.pos));mesh.setMatrixAt(i,m)});
        modelGroup.add(mesh);count+=items.length;
    }
    $('modelStatus').textContent=`碰撞 ${count}`;
}

const ROUTE_DISPLAY_LIFT=1;
function drawLine(points,color,dashed=false,group=scene,overlay=false){const g=new T.BufferGeometry().setFromPoints(points.map(p=>world(p).add(new T.Vector3(0,ROUTE_DISPLAY_LIFT,0))));
    const opts={color,depthTest:!overlay,depthWrite:!overlay};const line=new T.Line(g,dashed?new T.LineDashedMaterial({...opts,dashSize:4,gapSize:3}):new T.LineBasicMaterial(opts));if(dashed)line.computeLineDistances();if(overlay)line.renderOrder=10;group.add(line)}
const monsterLayer=new T.Group();scene.add(monsterLayer);
let recordedMonsters=[];
const MONSTER_RADIUS=100;
let lastMonsterX=NaN,lastMonsterZ=NaN,lastMonsterMode=null;
function updateNearbyMonsters(){
    if(!monsterLayer.children.length||!monsterLayer.visible)return;
    const nearby=!!overview,{x,z}=camera.position;
    if(nearby===lastMonsterMode&&(!nearby||(x===lastMonsterX&&z===lastMonsterZ)))return;
    lastMonsterMode=nearby;lastMonsterX=x;lastMonsterZ=z;
    let mobs=0,npcs=0;
    for(const layer of monsterLayer.children){
        const positions=layer.geometry.getAttribute('position');let count=0;
        for(const p of layer.userData.positions){const dx=p.x-x,dz=p.z-z;if(!nearby||dx*dx+dz*dz<=MONSTER_RADIUS**2)positions.setXYZ(count++,p.x,p.y,p.z)}
        positions.needsUpdate=true;layer.geometry.setDrawRange(0,count);
        if(layer.userData.npc)npcs+=count;else mobs+=count;
    }
    $('monsterCount').textContent=`怪点 ${mobs} · NPC ${npcs}${nearby?'（100 码内）':''}`;
}
function monsterMarkerTexture(npc){const c=document.createElement('canvas');c.width=c.height=32;const ctx=c.getContext('2d');
    for(const [radius,color] of [[15,npc?'#123365':'#351544'],[12,'#fff'],[9,npc?'#2995ff':'#d744ef']]){ctx.fillStyle=color;ctx.beginPath();ctx.arc(16,16,radius,0,2*Math.PI);ctx.fill()}
    const map=new T.CanvasTexture(c);map.colorSpace=T.SRGBColorSpace;return map;
}
const spawnMarkers=new Map();
function drawMonsterPoints(points){
    recordedMonsters=points;$('monsterCount').textContent='怪点 0 · NPC 0';$('focusMonsters').disabled=!points.length;
    lastMonsterMode=null;
    for(const npc of [false,true]){
        const positions=points.filter(p=>(p[3]===true)===npc).map(p=>world(p).add(new T.Vector3(0,1.2,0)));
        if(!positions.length)continue;
        const g=new T.BufferGeometry();g.setAttribute('position',new T.BufferAttribute(new Float32Array(positions.length*3),3).setUsage(T.DynamicDrawUsage));g.setDrawRange(0,0);
        if(!spawnMarkers.has(npc))spawnMarkers.set(npc,monsterMarkerTexture(npc));
        const layer=new T.Points(g,new T.PointsMaterial({map:spawnMarkers.get(npc),size:13,sizeAttenuation:false,transparent:true,alphaTest:.1,depthTest:false,depthWrite:false,toneMapped:false}));
        layer.userData={npc,positions};layer.renderOrder=npc?31:30;layer.frustumCulled=false;monsterLayer.add(layer);
    }
    invalidate();
}
$('markers').onchange=syncMonsterLayer;
$('focusMonsters').onclick=()=>{if(!recordedMonsters.length||overview)return;$('markers').checked=true;$('markers').onchange();const box=new T.Box3().setFromPoints(recordedMonsters.map(world));box.getCenter(controls.target);const d=Math.max(40,box.getSize(new T.Vector3()).length());camera.position.copy(controls.target).add(new T.Vector3(0,.95,.15).multiplyScalar(d*Math.max(1,1/camera.aspect)));controls.update();invalidate()};
$('pointNumbers').onchange=invalidate;
let checking=false;
let selectedWaypoint=-1, waypointLabels=[];
function isSelectedEdgeEndpoint(index){return edges[edgeIndex]?.includes(index)??false}
let waypointDrag=null, suppressWaypointClick=false;
function previewWaypoint(i,xyz){
    waypointLabels[i].point.copy(world(xyz));
    const line=draftLayer.children[0];
    if(line){
        const p=world(xyz);p.y+=.55;
        const positions=line.geometry.getAttribute('position');
        edges.forEach(([a,b],j)=>{
            if(a===i){positions.setXYZ(j*2,p.x,p.y,p.z);edgeLabels[j].a.copy(p)}
            if(b===i){positions.setXYZ(j*2+1,p.x,p.y,p.z);edgeLabels[j].b.copy(p)}
        });
        positions.needsUpdate=true;line.computeLineDistances();line.geometry.computeBoundingSphere();
    }
    if(overview)rebuildEyeRoute(i,xyz);
    $('waypointCoords').textContent=`#${i+1} · ${compactXYZ(xyz)}`;invalidate();
}
function finishWaypointDrag(commit=false,rebuilding=false){
    const drag=waypointDrag;if(!drag)return;
    waypointDrag=null;cancelAnimationFrame(drag.frame);
    const {button,id,index,moved,xyz,reconnect,target}=drag;
    if(button.hasPointerCapture(id))button.releasePointerCapture(id);
    if(!moved)return;
    suppressWaypointClick=true;
    if(reconnect){
        if(!rebuilding){
            if(!commit||!reconnectEdge(reconnect.edge,reconnect.end,target))$('edgeHint').textContent='端点未更换，已恢复原连线。';
            invalidate();
        }
        return;
    }
    if(commit&&xyz){route[index]=xyz.map(v=>Number(v.toFixed(3)));draftChanged();$('edgeHint').textContent=`路点 #${index+1} 已更新`}
    else if(!rebuilding){previewWaypoint(index,route[index]);selectWaypoint(selectedWaypoint);if(commit)$('edgeHint').textContent=`路点 #${index+1} 未移动：松手处没有可用落点`}
}
function bindWaypointDrag(button,index){
    button.onpointerdown=e=>{
        if(e.button!==0)return;
        e.stopPropagation();suppressWaypointClick=false;
        if(waypointDrag||(selectedWaypoint!==index&&!isSelectedEdgeEndpoint(index))||checking||lookPointer!==null||lookPending||menuLink||landing||!loadedBounds)return;
        const r=$('view').getBoundingClientRect(),p=projectOnMap(world(route[index]),r);if(!p)return;
        button.setPointerCapture(e.pointerId);
        const reconnect=isSelectedEdgeEndpoint(index)?{edge:edgeIndex,end:edges[edgeIndex].indexOf(index)}:null;
        waypointDrag={button,index,id:e.pointerId,x:e.clientX,y:e.clientY,dx:r.left+p[0]-e.clientX,dy:r.top+p[1]-e.clientY,moved:false,frame:0,xyz:null,reconnect,target:-1};
    };
    function move(d,x,y){
        if(d.reconnect){
            const target=mapTarget(x,y,false);
            d.target=target.kind==='point'?target.index:-1;d.pointer=[x,y];invalidate();return;
        }
        const r=$('view').getBoundingClientRect();
        x+=d.dx;y+=d.dy;
        const hit=x>=r.left&&x<r.right&&y>=r.top&&y<r.bottom?surfaceAt(x,y):null;
        d.xyz=hit?worldXYZ(hit.point):null;
        previewWaypoint(d.index,d.xyz??route[d.index]);
    }
    button.onpointermove=e=>{
        const d=waypointDrag;if(d?.id!==e.pointerId||d.button!==button)return;
        if(!d.moved&&Math.hypot(e.clientX-d.x,e.clientY-d.y)<=5)return;
        d.moved=true;d.pointer=[e.clientX,e.clientY];if(!d.frame)d.frame=requestAnimationFrame(()=>{d.frame=0;move(d,...d.pointer)});
    };
    button.onpointerup=e=>{const d=waypointDrag;if(d?.id!==e.pointerId||d.button!==button)return;if(d.moved)move(d,e.clientX,e.clientY);finishWaypointDrag(!checking)};
    button.onpointercancel=button.onlostpointercapture=e=>{if(waypointDrag?.id===e.pointerId&&waypointDrag.button===button)finishWaypointDrag()};
}
window.addEventListener('blur',()=>finishWaypointDrag());
document.addEventListener('keydown',e=>{if(e.key==='Escape')finishWaypointDrag()});
function positionWaypointLabels(){
    positionEdges();
    const layer=$('waypointLabels');layer.hidden=lookPointer!==null||lookPending||document.pointerLockElement===lookCanvas;if(layer.hidden)return;
    const position=new T.Vector3();
    for(const [i,{button,point}] of waypointLabels.entries()){const endpoint=isSelectedEdgeEndpoint(i);button.classList.toggle('edge-endpoint',endpoint);button.classList.toggle('dot',!$('pointNumbers').checked&&i!==selectedWaypoint&&!endpoint);position.copy(point);position.y+=overview?ROUTE_DISPLAY_LIFT:.65;position.project(camera);button.hidden=Math.abs(position.x)>1||Math.abs(position.y)>1||Math.abs(position.z)>1;
        if(!button.hidden){button.style.left=`${(position.x+1)*50}%`;button.style.top=`${(1-position.y)*50}%`}}
}
function selectWaypoint(index){
    selectedWaypoint=Number.isInteger(index)&&index>=0&&index<route.length?index:-1;
    $('waypointSelect').value=selectedWaypoint<0?'':String(selectedWaypoint);
    $('deleteWaypoint').disabled=checking||selectedWaypoint<0;
    if(selectedWaypoint>=0){edgeIndex=-1;$('edgeHint').textContent='';positionEdges()}
    $('waypointCoords').textContent=selectedWaypoint<0?'':`#${selectedWaypoint+1} · ${route[selectedWaypoint].map((v,i)=>`${'XYZ'[i]}: ${v.toFixed(3)}`).join('，')}`;
    waypointLabels.forEach(({button},i)=>button.setAttribute('aria-pressed',String(i===selectedWaypoint)));invalidate();
}
function rebuildWaypointLabels(){
    const layer=$('waypointLabels'),select=$('waypointSelect');layer.replaceChildren();select.replaceChildren(new Option('选择编号',''));
    waypointLabels=route.map((xyz,i)=>{const button=document.createElement('button');button.type='button';button.className='waypoint';button.textContent=i+1;button.title=`路点 ${i+1}: ${xyz.join(', ')}`;bindWaypointDrag(button,i);button.onclick=()=>{if(suppressWaypointClick){suppressWaypointClick=false;return}selectWaypoint(i)};layer.append(button);select.add(new Option(`路点 ${i+1}`,i));return {button,point:world(xyz)}});
    selectWaypoint(selectedWaypoint);
}
$('waypointSelect').onchange=e=>selectWaypoint(e.target.value===''?-1:Number(e.target.value));
$('deleteWaypoint').onclick=()=>{if(!checking&&selectedWaypoint>=0)removeWaypoint(selectedWaypoint,false)};
const draftLayer=new T.Group();scene.add(draftLayer);
const eyeRouteLayer=new T.Group();eyeRouteLayer.visible=false;scene.add(eyeRouteLayer);
function rebuildEyeRoute(previewIndex=-1,previewXYZ=null){
    unload(eyeRouteLayer);
    if(!route.length)return;
    const points=route.map((xyz,i)=>world(i===previewIndex?previewXYZ:xyz).add(new T.Vector3(0,ROUTE_DISPLAY_LIFT,0)));
    const incoming=points.map(()=>[]),outgoing=points.map(()=>[]),segments=[];
    for(const [a,b] of edges){
        const delta=points[b].clone().sub(points[a]);
        const length=delta.length();if(length<.001)continue;
        delta.divideScalar(length);outgoing[a].push(delta);incoming[b].push(delta);
        segments.push({a,b,length,delta});
    }
    const transform=new T.Object3D(),up=new T.Vector3(0,1,0);
    if(segments.length){
        // Draw covered portions against the scene depth before drawing the solid route.
        const tube=()=>new T.CylinderGeometry(.085,.085,1,6);
        const occluded=new T.InstancedMesh(tube(),new T.MeshBasicMaterial({color:'#b8a064',depthFunc:T.GreaterDepth,depthWrite:false}),segments.length);
        occluded.renderOrder=8;eyeRouteLayer.add(occluded);
        const lines=new T.InstancedMesh(tube(),new T.MeshBasicMaterial({color:'#ffd152'}),segments.length);
        lines.renderOrder=9;
        segments.forEach(({a,b,length,delta},i)=>{
            transform.position.copy(points[a]).lerp(points[b],.5);
            transform.quaternion.setFromUnitVectors(up,delta);transform.scale.set(1,length,1);
            transform.updateMatrix();lines.setMatrixAt(i,transform.matrix);occluded.setMatrixAt(i,transform.matrix);
        });
        eyeRouteLayer.add(lines);
    }
    const marks=new T.InstancedMesh(new T.SphereGeometry(1,8,6),new T.MeshBasicMaterial({color:0xffffff}),points.length);
    marks.renderOrder=9;
    const corner=new T.Color('#ffd152'),ordinary=new T.Color('#fff8df'),straightLimit=Math.cos(Math.PI/8);
    transform.quaternion.identity();
    points.forEach((p,i)=>{
        const prominent=incoming[i].length!==1||outgoing[i].length!==1||incoming[i][0].dot(outgoing[i][0])<straightLimit;
        transform.position.copy(p);transform.scale.setScalar(prominent ? .24 : .11);transform.updateMatrix();
        marks.setMatrixAt(i,transform.matrix);marks.setColorAt(i,prominent?corner:ordinary);
    });
    eyeRouteLayer.add(marks);
}
function orderedEdges(n,loop){const list=Array.from({length:Math.max(0,n-1)},(_,i)=>[i,i+1]);if(loop&&n>2)list.push([n-1,0]);return list}
let loop=false, edges=[], closing=null;
let edgeIndex=-1, edgeLabels=[];
function uniqueEdge(a,b){return a!==b&&!edges.some(([x,y])=>x===a&&y===b)}
function clearEdgePick(){edgeIndex=-1}
function removeWaypoint(i,reconnect){
    const incoming=edges.filter(e=>e[1]===i),outgoing=edges.filter(e=>e[0]===i);
    edges=edges.filter(e=>!e.includes(i));
    if(reconnect&&incoming.length===1&&outgoing.length===1&&uniqueEdge(incoming[0][0],outgoing[0][1])){
        const edge=[incoming[0][0],outgoing[0][1]];edges.push(edge);if(closing===incoming[0]||closing===outgoing[0])closing=edge;
    }
    if(closing&&!edges.includes(closing)){closing=null;loop=false}
    for(const edge of edges)for(let k=0;k<2;k++)if(edge[k]>i)edge[k]--;
    route.splice(i,1);selectedWaypoint=-1;clearEdgePick();draftChanged();
}
function addWaypoint(xyz,linkPrevious=false){
    const i=route.length;route.push(xyz.map(v=>Number(v.toFixed(3))));
    if(i&&linkPrevious)edges.push([i-1,i]);
    selectedWaypoint=i;clearEdgePick();
    draftChanged();
}
function selectEdge(i){selectWaypoint(-1);edgeIndex=i;positionEdges();$('edgeHint').textContent=`已选线段 #${edges[i][0]+1} → #${edges[i][1]+1} · 拖动端点可换接路点`;invalidate()}
function canReconnectEdge(index,end,target){
    const edge=edges[index];
    if(!edge||!(end===0||end===1)||!route[target]||edge.includes(target))return false;
    const next=[...edge];next[end]=target;
    return !edges.some(([a,b],i)=>i!==index&&a===next[0]&&b===next[1]);
}
function reconnectEdge(index,end,target){
    if(!canReconnectEdge(index,end,target))return false;
    const edge=edges[index];
    edge[end]=target; // Preserve the identity of the closing edge for export and undo.
    draftChanged();selectEdge(index);$('edgeHint').textContent=`已重接 #${edge[0]+1} → #${edge[1]+1}`;return true;
}
function rebuildEdgePicker(){
    edgeLabels=edges.map(([a,b])=>({a:world(route[a]).add(new T.Vector3(0,.55,0)),b:world(route[b]).add(new T.Vector3(0,.55,0))}));
}
function positionEdges(){const svg=$('edgeOverlay'),edge=edgeLabels[edgeIndex],r=$('view').getBoundingClientRect();
    const drag=waypointDrag?.moved&&waypointDrag.reconnect?.edge===edgeIndex?waypointDrag:null;
    let projected=null,dashed=false;
    if(edge&&lookPointer===null&&!lookPending&&menuLink?.reconnect?.edge!==edgeIndex){
        if(!drag)projected=projectMapEdge(edge,r);
        else{
            const {end}=drag.reconnect;
            const fixed=end===0?edge.b:edge.a;
            if(!checking&&canReconnectEdge(edgeIndex,end,drag.target)){
                const target=waypointLabels[drag.target].point.clone().add(new T.Vector3(0,.55,0));
                projected=projectMapEdge(end===0?{a:target,b:fixed}:{a:fixed,b:target},r);
            }else{
                const anchor=projectOnMap(edgeDisplayPoint(fixed),r);
                if(anchor)projected=[anchor,[drag.pointer[0]-r.left,drag.pointer[1]-r.top]];
                dashed=true;
            }
        }
    }
    svg.style.display=projected?'block':'none';if(!projected)return;svg.hidden=false;
    const [a,b]=projected;
    if(dashed)selectedEdgeStroke.setAttribute('stroke-dasharray','16 18');else selectedEdgeStroke.removeAttribute('stroke-dasharray');
    for(const [key,value] of Object.entries({x1:a[0],y1:a[1],x2:b[0],y2:b[1]}))svg.firstElementChild.setAttribute(key,value);
}
function removeEdge(index){const [edge]=edges.splice(index,1);if(edge===closing){closing=null;loop=false}clearEdgePick();draftChanged()}

const mapView=$('view'),routeMenu=$('routeMenu'),linkPreview=$('linkPreview');
const selectedEdgeStroke=$('selectedEdgeStroke');
selectedEdgeStroke.addEventListener('pointerdown',e=>{if(e.button===0)e.stopPropagation()});
let rightPress=null, menuLink=null, linkPress=null;
function closeRouteMenu(){routeMenu.hidden=true}
function cancelMenuLink(){menuLink=null;linkPress=null;linkPreview.style.display='none'}
function projectOnMap(point,rect){const p=point.clone().project(camera);return Math.abs(p.z)<=1?[(p.x+1)*rect.width/2,(1-p.y)*rect.height/2]:null}
function edgeDisplayPoint(p){return overview?p.clone().add(new T.Vector3(0,ROUTE_DISPLAY_LIFT-.55,0)):p}
function projectMapEdge({a,b},rect){
    a=edgeDisplayPoint(a);b=edgeDisplayPoint(b);
    const view=camera.matrixWorldInverse.elements;
    const depth=p=>-(view[2]*p.x+view[6]*p.y+view[10]*p.z+view[14]);
    const da=depth(a),db=depth(b),near=camera.near+1e-5,far=camera.far-1e-5;
    if(Math.max(da,db)<near||Math.min(da,db)>far)return null;
    const clip=(p,q,d,e)=>d<near||d>far?p.clone().lerp(q,(T.MathUtils.clamp(d,near,far)-d)/(e-d)):p;
    const p=projectOnMap(clip(a,b,da,db),rect),q=projectOnMap(clip(b,a,db,da),rect);
    return p&&q?[p,q]:null;
}
function pointSegmentDistance(x,y,a,b){const dx=b[0]-a[0],dy=b[1]-a[1],t=T.MathUtils.clamp(((x-a[0])*dx+(y-a[1])*dy)/(dx*dx+dy*dy||1),0,1);return Math.hypot(x-a[0]-t*dx,y-a[1]-t*dy)}
function mapTarget(clientX,clientY,resolveSurface=true){
    const r=mapView.getBoundingClientRect(),x=clientX-r.left,y=clientY-r.top;
    const element=document.elementFromPoint(clientX,clientY),hit=element?.closest('.waypoint');
    if(hit){const index=waypointLabels.findIndex(entry=>entry.button===hit);if(index>=0)return {kind:'point',index}}
    // Browser hit testing uses the same clipped circle and SVG stroke drawn on screen.
    if(element===selectedEdgeStroke&&edgeLabels[edgeIndex])return {kind:'edge',index:edgeIndex};
    camera.updateMatrixWorld();
    let best=7, index=-1;
    edgeLabels.forEach((edge,i)=>{if(i===edgeIndex)return;const segment=projectMapEdge(edge,r);if(!segment)return;const d=pointSegmentDistance(x,y,...segment);if(d<best){best=d;index=i}});
    if(index>=0)return {kind:'edge',index};
    const surface=resolveSurface&&loadedBounds?surfaceAt(clientX,clientY):null;
    return {kind:'ground',xyz:surface?worldXYZ(surface.point):null};
}
// Register additional commands here; availability is evaluated for the clicked object.
const mapCommands=[
    {label:'新增点',enabled:c=>c.kind==='ground'&&!!c.xyz,run:c=>addWaypoint(c.xyz)},
    {label:'新增点（自动连线）',enabled:c=>c.kind==='ground'&&!!c.xyz,run:c=>addWaypoint(c.xyz,true)},
    {label:'删除点',enabled:c=>c.kind==='point',run:c=>removeWaypoint(c.index,false)},
    {label:'新增线',enabled:c=>c.kind==='point',run:(c,x,y)=>{selectWaypoint(c.index);menuLink={from:c.index,x,y};$('edgeHint').textContent='左键点另一个路点完成连线，点空地或按 Esc 取消。';invalidate()}},
    {label:'删除线',enabled:c=>c.kind==='edge',run:c=>removeEdge(c.index)},
    ...[0,1].map(end=>({label:end===0?'编辑线：更换起点':'编辑线：更换终点',enabled:c=>c.kind==='edge',run:(c,x,y)=>{
        selectEdge(c.index);menuLink={from:edges[c.index][1-end],x,y,reconnect:{edge:c.index,end}};
        $('edgeHint').textContent='左键选择新的路点；点空地或按 Esc 恢复原连线。';invalidate();
    }})),
    {label:'撤销（Ctrl+Z）',enabled:()=>!recording&&!!undoStack.length,run:()=>stepHistory(undoStack,redoStack)},
    {label:'重做（Ctrl+Y）',enabled:()=>!recording&&!!redoStack.length,run:()=>stepHistory(redoStack,undoStack)},
];
function openRouteMenu(x,y,target=null){
    closeRouteMenu();cancelMenuLink();target??=mapTarget(x,y);const r=mapView.getBoundingClientRect();
    if(target.kind==='point')selectWaypoint(target.index);
    if(target.kind==='edge')selectEdge(target.index);
    routeMenu.replaceChildren();for(const command of mapCommands){const button=document.createElement('button');button.type='button';button.textContent=command.label;button.disabled=checking||!command.enabled(target);button.onclick=()=>{closeRouteMenu();if(!checking)command.run(target,x,y)};routeMenu.append(button)}
    routeMenu.hidden=false;routeMenu.style.left=`${Math.max(0,Math.min(x-r.left,r.width-routeMenu.offsetWidth))}px`;routeMenu.style.top=`${Math.max(0,Math.min(y-r.top,r.height-routeMenu.offsetHeight))}px`;
}
function positionLinkPreview(){
    const link=menuLink;
    const visible=!!link&&lookPointer===null&&!lookPending;linkPreview.style.display=visible?'block':'none';if(!visible)return;
    const r=mapView.getBoundingClientRect(),p=projectOnMap(waypointLabels[link.from].point.clone().add(new T.Vector3(0,overview?ROUTE_DISPLAY_LIFT:.65,0)),r),line=linkPreview.firstElementChild;
    line.style.display=p?'':'none';if(!p)return;
    for(const [key,value] of Object.entries({x1:p[0],y1:p[1],x2:link.x-r.left,y2:link.y-r.top}))line.setAttribute(key,value);
}
mapView.addEventListener('contextmenu',e=>e.preventDefault());
routeMenu.addEventListener('pointerdown',e=>e.stopPropagation());
mapView.addEventListener('pointerdown',e=>{
    if(routeMenu.contains(e.target))return;
    if(menuLink&&e.button===0)linkPress={x:e.clientX,y:e.clientY,dragged:false};
    if(e.button===2){
        finishWaypointDrag();closeRouteMenu();queuedEyeMenu=null;
        const target=overview?mapTarget(e.clientX,e.clientY,false):null;
        rightPress={id:e.pointerId,x:e.clientX,y:e.clientY,time:performance.now(),dragged:false,eye:!!overview,dx:0,dy:0,target:target?.kind==='ground'?null:target};
        if(overview)beginLook(e);
    }
},true);
window.addEventListener('pointermove',e=>{if(rightPress?.id===e.pointerId&&document.pointerLockElement!==lookCanvas&&Math.hypot(e.clientX-rightPress.x,e.clientY-rightPress.y)>5)rightPress.dragged=true;if(linkPress&&Math.hypot(e.clientX-linkPress.x,e.clientY-linkPress.y)>5)linkPress.dragged=true;if(menuLink){menuLink.x=e.clientX;menuLink.y=e.clientY;invalidate()}});
function releaseRightPress(e){if(e.button!==2||!rightPress||('pointerId' in e&&rightPress.id!==e.pointerId))return;const p=rightPress;rightPress=null;
    const r=mapView.getBoundingClientRect();
    if(p.eye){
        if(overview&&!p.dragged&&performance.now()-p.time<500)queuedEyeMenu={x:p.x,y:p.y,target:p.target};
        stopLook();flushEyeMenu();return;
    }
    if(!p.dragged&&e.clientX>=r.left&&e.clientX<r.right&&e.clientY>=r.top&&e.clientY<r.bottom&&Math.hypot(e.clientX-p.x,e.clientY-p.y)<=5&&performance.now()-p.time<500)openRouteMenu(e.clientX,e.clientY)
}
window.addEventListener('pointerup',releaseRightPress);
window.addEventListener('mouseup',e=>{if(rightPress?.eye)releaseRightPress(e)});
window.addEventListener('pointercancel',e=>{if(rightPress?.id===e.pointerId){rightPress=queuedEyeMenu=null;stopLook()}});window.addEventListener('blur',()=>{rightPress=queuedEyeMenu=null;closeRouteMenu();cancelMenuLink()});
mapView.addEventListener('click',e=>{if(!menuLink||routeMenu.contains(e.target))return;e.stopImmediatePropagation();if(!linkPress||linkPress.dragged)return;const {from,reconnect}=menuLink,target=mapTarget(e.clientX,e.clientY,false);cancelMenuLink();
    if(reconnect){if(checking||target.kind!=='point'||!reconnectEdge(reconnect.edge,reconnect.end,target.index))$('edgeHint').textContent='端点未更换，已恢复原连线。';invalidate();return}
    if(!checking&&target.kind==='point'&&uniqueEdge(from,target.index)){edges.push([from,target.index]);draftChanged();$('edgeHint').textContent='已保存连线。'}else $('edgeHint').textContent='已取消连线。';
},true);
document.addEventListener('pointerdown',e=>{if(!routeMenu.contains(e.target))closeRouteMenu()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeRouteMenu();if(menuLink){cancelMenuLink();$('edgeHint').textContent='已取消连线。'}}});
let recording=null;
function startTrack(){recording={points:[],breaks:new Set(),gap:false,last:-Infinity};sampleTrack(performance.now())}
function sampleTrack(time,force=false){
    if(!recording||recording.points.length>=4000||(!force&&time-recording.last<200))return;
    recording.last=time;
    const {points,breaks}=recording,point=eyeGroundPoint();
    if(!point){recording.gap=true;$('recordStatus').textContent=collisionReady?'● 录制中：正下方没有落点，跳过此处。':'● 录制中：等待碰撞数据。';return}
    const previous=points.at(-1);
    if(!previous||recording.gap||dist(point,previous)>=(force ? .05 : .5)){
        if(recording.gap)breaks.add(points.length);
        points.push(point.map(v=>Number(v.toFixed(3))));recording.gap=false;
    }
    $('recordStatus').textContent='● 正在记录贴地轨迹，按 R 停止。';
    if(!force&&points.length>=4000)finishEyeTrack();
}
function stopTrack(){
    if(!recording)return;
    sampleTrack(performance.now(),true);const {points,breaks}=recording;recording=null;
    if(!points.length){$('recordStatus').textContent='没有采到有效落点，未生成轨迹。';return}
    const start=route.length;route.push(...points);
    for(let i=1;i<points.length;i++)if(!breaks.has(i))edges.push([start+i-1,start+i]);
    draftChanged();$('recordStatus').textContent=`已保存贴地轨迹：${points.length} 个采样点。`;
}
const draftStoragePrefix='route-preview-draft:v1:';
const storageKey=()=>draftStoragePrefix+selectedMap();
const draftData=()=>({schema:'patrol-draft/v1',source:$('region').value,loop,waypoints:route.map(xyz=>({xyz})),edges,closingEdge:edges.indexOf(closing),nav_validated:false});
function validDraft(d){return d?.schema==='patrol-draft/v1'&&typeof d.loop==='boolean'&&Array.isArray(d.waypoints)&&d.waypoints.every(p=>Array.isArray(p?.xyz)&&p.xyz.length===3&&p.xyz.every(Number.isFinite))&&(d.edges===undefined||Array.isArray(d.edges)&&d.edges.every(e=>Array.isArray(e)&&e.length===2&&e[0]!==e[1]&&e.every(i=>Number.isInteger(i)&&i>=0&&i<d.waypoints.length)))}
function applyDraft(d){route.splice(0,route.length,...d.waypoints.map(p=>p.xyz));edges=d.edges?d.edges.map(e=>[...e]):orderedEdges(route.length,d.loop);closing=d.edges?edges[d.closingEdge]??null:d.loop&&route.length>2?edges.at(-1):null;loop=d.loop;selectedWaypoint=-1;clearEdgePick()}
function storeDraft(){if(!selectedMap())return;try{localStorage.setItem(storageKey(),JSON.stringify(draftData()));$('saveStatus').textContent='已暂存编辑进度';if(![...$('savedRoutes').options].some(o=>o.value==='recent'))refreshNamed($('savedRoutes').value)}catch{$('saveStatus').textContent='本地暂存失败，请导出 JSON 备份'}}
const undoStack=[],redoStack=[];
let currentSnapshot=null, savedRouteShape='';
function routeShape(){return JSON.stringify([route,edges,loop,edges.indexOf(closing)])}
function canReplaceRoute(){return routeShape()===savedRouteShape||confirm('当前路线有未保存的改动。放弃这些改动？')}
function redrawAndSave(){unload(paths);$('result').replaceChildren();refreshDraft();storeDraft()}
function draftChanged(){const next=JSON.stringify(draftData());if(currentSnapshot!==null&&next!==currentSnapshot){undoStack.push(currentSnapshot);if(undoStack.length>50)undoStack.shift();redoStack.length=0}currentSnapshot=next;redrawAndSave()}
function stepHistory(from,to){if(checking||recording||!from.length)return;const snapshot=from.pop(),d=JSON.parse(snapshot);to.push(currentSnapshot);applyDraft(d);currentSnapshot=snapshot;
    if($('region').value!==d.source&&[...$('region').options].some(o=>o.value===d.source)){
        if(overview)exitEye();$('region').value=previousRegion=d.source;loadRegion();
    }redrawAndSave()}
document.addEventListener('keydown',e=>{if(!(e.ctrlKey||e.metaKey)||e.altKey||e.defaultPrevented||e.target?.closest?.('input,textarea,select,[contenteditable]'))return;
    const key=e.key.toLowerCase();if(key==='z'||key==='y'){e.preventDefault();if(e.repeat)return;if(key==='y'||e.shiftKey)stepHistory(redoStack,undoStack);else stepHistory(undoStack,redoStack)}
});
const namedKey=()=>storageKey()+':named';
function namedDrafts(){const data=JSON.parse(readMapStorage(draftStoragePrefix,':named')||'[]');return Array.isArray(data)?data:[]}
const serverRoutes=new Map();
const libraryRevisions=new Map();
let libraryBusy=false;
let openedServerRoute=null;
function resetRouteHistory(){
    undoStack.length=redoStack.length=0;
    currentSnapshot=JSON.stringify(draftData());
}
async function libraryRequest(map,item){
    const response=await fetch('/route-library?'+encodeURIComponent(map),item?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(item)}:{cache:'no-store'});
    const result=await response.json();
    if(!response.ok)throw Object.assign(Error(result.error||'服务器请求失败'),{status:response.status});
    return result;
}
async function loadServerRoutes(map=selectedMap()){
    if(!map)return;
    const revision=libraryRevisions.get(map)||0;
    try{const entries=await libraryRequest(map);if((libraryRevisions.get(map)||0)!==revision)return;serverRoutes.set(map,entries);if(selectedMap()===map)refreshNamed($('savedRoutes').value)}
    catch{if(selectedMap()===map)$('saveStatus').textContent='未能读取服务器路线库，可重新选择地图重试'}
}
const seededRoutes=[
    ...[
        ['01_05_durotar_valley_of_trials','杜隆塔尔 1–5 · 试炼谷'],
        ['03_05_durotar_valley_scorpids','杜隆塔尔 3–5 · 试炼谷蝎群'],
        ['05_09_durotar_razorhill_south','杜隆塔尔 5–9 · 剃刀岭南'],
        ['09_12_durotar_farwatch_east','杜隆塔尔 9–12 · 远望岗哨东'],
    ].map(([id,name])=>({id,name,source:'durotar',loop:true,asset:'/preview-planned-route?'+id})),
    ...[
        ['12_13_barrens_farwatch','贫瘠之地 12–13 · 远望岗哨','barrens'],
        ['13_15_barrens_kurall_north','贫瘠之地 13–15 · 库尔拉尔北','barrens'],
        ['15_18_barrens_kurall_south','贫瘠之地 15–18 · 库尔拉尔南','barrens'],
        ['19_20_barrens_nw','贫瘠之地 19–20 · 西北','barrens'],
        ['21_22_barrens_south','贫瘠之地 21–22 · 南部','barrens'],
        ['24_26_barrens_south_beasts','贫瘠之地 24–26 · 南部野兽区','barrens'],
        ['27_30_ashenvale_splintertree','灰谷 27–30 · 碎木岗哨','ashenvale'],
    ].map(([id,name,source])=>({id,name,source,loop:true,asset:'/preview-planned-route?'+id})),
    {id:'gadgetzan',name:'塔纳利斯 40–44 · 加基森沙地闭环',source:'gadgetzan',loop:true,asset:'/preview-planned-route?gadgetzan'},
    {id:'valormok',name:'艾萨拉 44–48 · 瓦罗莫克闭环',source:'valormok',loop:true,asset:'/preview-planned-route?valormok'},
    {id:'bearshead',name:'艾萨拉 48–51 · 熊头东北闭环',source:'bearshead',loop:true,asset:'/preview-planned-route?bearshead'},
    {id:'grinding_loop',name:'练级闭环',source:'brackenwall',loop:true},
    {id:'theramore_vendor_highway',name:'塞拉摩商人路线',source:'dustwallow',loop:false},
    {id:'dustwallow-ooze',name:'软泥怪（97 点导出恢复）',source:'dustwallow',loop:true,asset:'/preview-dustwallow-ooze'},
    {id:'wintergps',name:'冬泉谷 57–60 GPS 闭环',source:'winterspring-north',loop:true,stage:'57_60_winterspring_wintergps'},
    {id:'wintergps-original',name:'冬泉谷 57–60 · 原始贴地规划',source:'winterspring-north',loop:true,asset:'/preview-planned-route?winterspring-wintergps'},
];
function routeLibrary(){
    const map=selectedMap();if(!map)return [];
    let entries=[],recent;
    try{entries=namedDrafts().filter(entry=>typeof entry?.name==='string'&&validDraft(entry.data)&&(!entry.data.source||mapForRegion(entry.data.source)===map));recent=JSON.parse(readMapStorage(draftStoragePrefix)||'null')}catch{}
    const persisted=serverRoutes.get(map)||[];
    entries=entries.filter(entry=>!persisted.some(saved=>saved.name===entry.name));
    return [...seededRoutes.filter(seed=>mapForRegion(seed.source)===map&&![...persisted,...entries].some(entry=>entry.name===seed.name)).map(seed=>({key:'seed:'+seed.id,name:seed.name,load:async()=>{
        const points=seed.asset?await get(seed.asset):seed.stage?(await get('/plans/'+seed.stage)).patrol:(await get('/preview-dustwallow-routes'))[seed.id];
        return {schema:'patrol-draft/v1',source:seed.source,loop:seed.loop,waypoints:points.map(xyz=>({xyz})),nav_validated:false};
    }})), ...persisted.map(entry=>({key:'server:'+entry.name,name:entry.name,removable:true,load:()=>entry.data})), ...entries.map(entry=>({key:'user:'+entry.name,name:entry.name,removable:true,load:()=>entry.data})),
    ...(validDraft(recent)&&recent.waypoints.length&&mapForRegion(recent.source)===map?[{key:'recent',name:'恢复最近编辑',load:()=>recent}]:[])];
}
function updateLibraryButtons(){const value=$('savedRoutes').value;$('loadSaved').disabled=libraryBusy||!value;$('deleteSaved').disabled=libraryBusy||!['user:','server:'].some(prefix=>value.startsWith(prefix));$('saveRouteAs').disabled=$('saveRoute').disabled=libraryBusy||!selectedMap()||!route.length}
function refreshNamed(selected=''){const list=$('savedRoutes'),entries=routeLibrary();list.replaceChildren(new Option(!selectedMap()?'先选择地图':entries.length?'选择路线':'此地图暂无路线',''));for(const {name,key} of entries)list.add(new Option(name,key));list.value=entries.some(e=>e.key===selected)?selected:'';list.disabled=$('routeFile').disabled=!selectedMap();updateLibraryButtons()}
async function saveCurrentRoute(saveAs){
    const map=selectedMap();if(!map||!route.length||libraryBusy)return;
    if(waypointDrag){$('saveStatus').textContent='请先松开鼠标，完成路点拖动后再保存。';return}
    const opened=openedServerRoute?.map===map?openedServerRoute:null;
    const overwrite=!!opened&&!saveAs;
    let name=opened?.name;
    if(!overwrite){
        const now=new Date(),stamp=new Date(now-now.getTimezoneOffset()*60000).toISOString().slice(0,16).replace('T',' ').replace(':','-');
        name=prompt(saveAs?'另存为：路线名称':'路线名称',opened?`${Array.from(opened.name).slice(0,117).join('')} 副本`:`${mapNames[map]} ${stamp}`)?.trim();
        if(!name)return;
        if(routeLibrary().some(e=>e.name===name&&e.key!=='recent')){$('saveStatus').textContent='已有同名路线，请使用其他名称。';return}
    }
    const data=JSON.parse(JSON.stringify(draftData())),shape=routeShape();
    libraryBusy=true;updateLibraryButtons();$('saveStatus').textContent='正在保存到服务器…';
    try{
        await libraryRequest(map,{action:'save',name,data,overwrite});
        const entries=await libraryRequest(map),stored=entries.find(e=>e.name===name);
        if(!stored||JSON.stringify(stored.data)!==JSON.stringify(data))throw Error('服务器回读与待保存路线不一致');
        libraryRevisions.set(map,(libraryRevisions.get(map)||0)+1);serverRoutes.set(map,entries);
        openedServerRoute={map,name};savedRouteShape=shape;refreshNamed('server:'+name);
        $('saveStatus').textContent=`保存成功：「${name}」已写入服务器并回读确认（${data.waypoints.length} 点 · ${data.edges.length} 线）`;
    }catch(error){$('saveStatus').textContent=`保存失败：${error.message}。请重试或导出备份。`}
    finally{libraryBusy=false;updateLibraryButtons()}
}
$('saveRoute').onclick=()=>saveCurrentRoute(false);
$('saveRouteAs').onclick=()=>saveCurrentRoute(true);
$('deleteSaved').onclick=async()=>{
    const map=selectedMap(),entry=routeLibrary().find(e=>e.key===$('savedRoutes').value);
    if(!entry?.removable||libraryBusy)return;
    const onServer=entry.key.startsWith('server:');
    if(!confirm(`从${onServer?'服务器路线库':'此浏览器'}删除「${entry.name}」？`))return;
    libraryBusy=true;updateLibraryButtons();
    try{if(onServer){
        await libraryRequest(map,{action:'delete',name:entry.name});libraryRevisions.set(map,(libraryRevisions.get(map)||0)+1);serverRoutes.set(map,(serverRoutes.get(map)||[]).filter(e=>e.name!==entry.name));
        if(openedServerRoute?.map===map&&openedServerRoute.name===entry.name){openedServerRoute=null;savedRouteShape=''}
    }else localStorage.setItem(namedKey(),JSON.stringify(namedDrafts().filter(d=>d?.name!==entry.name)));
    if(selectedMap()===map)refreshNamed();$('saveStatus').textContent=`已从${onServer?'服务器路线库':'此浏览器'}删除「${entry.name}」`}
    catch(error){$('saveStatus').textContent=`删除失败：${error.message}`}finally{libraryBusy=false;updateLibraryButtons()}
};
$('loadSaved').onclick=async()=>{
    if(checking||overview||libraryBusy)return;
    const map=selectedMap(),entry=routeLibrary().find(v=>v.key===$('savedRoutes').value);
    if(!entry||!canReplaceRoute())return;
    const before=JSON.stringify(draftData());libraryBusy=true;updateLibraryButtons();
    try{const d=await entry.load();if(!validDraft(d))throw Error('路线格式无效');
        if(checking||overview||JSON.stringify(draftData())!==before){$('saveStatus').textContent='当前编辑内容已变化，请重新打开路线';return}
        const source=canonicalSource(d.source);
        applyDraft(d);if(mapForRegion(source)===selectedMap()&&$('region').value!==source){$('region').value=previousRegion=source;loadRegion()}
        openedServerRoute=entry.key.startsWith('server:')?{map,name:entry.name}:null;
        savedRouteShape=entry.key==='recent'?'':routeShape();resetRouteHistory();draftChanged();$('navigationHint').textContent=`已打开「${entry.name}」`;if(loadedBounds)$('fit').click();
    }catch{$('saveStatus').textContent='路线读取失败'}finally{libraryBusy=false;updateLibraryButtons()}
};
$('savedRoutes').onchange=updateLibraryButtons;
$('routeFile').onchange=async e=>{const input=e.target,file=input.files[0];input.value='';if(!file||checking||overview)return;
    if(libraryBusy)return;
    try{const d=JSON.parse((await file.text()).replace(/^\uFEFF/,''));if(!validDraft(d))throw Error('格式或坐标无效');if(checking||overview||libraryBusy)return;
        if(!selectedMap()||d.source&&mapForRegion(d.source)!==selectedMap())throw Error('请先打开对应地图再导入');
        if(!canReplaceRoute())return;
        applyDraft(d);
        const source=canonicalSource(d.source);
        if(source&&source!==$('region').value){$('region').value=previousRegion=source;loadRegion()}
        openedServerRoute=null;savedRouteShape=routeShape();resetRouteHistory();draftChanged();$('saveStatus').textContent='已导入 · '+$('saveStatus').textContent;
    }catch(err){$('saveStatus').textContent='导入失败：'+err.message}
};
function refreshDraft(){
    finishWaypointDrag(false,true);
    closeRouteMenu();cancelMenuLink();
    unload(draftLayer);
    if(edges.length){const geometry=new T.BufferGeometry().setFromPoints(edges.flatMap(e=>e.map(i=>world(route[i]).add(new T.Vector3(0,.55,0)))));
        const line=new T.LineSegments(geometry,new T.LineDashedMaterial({color:'#41484d',dashSize:4,gapSize:3,depthTest:false,depthWrite:false,toneMapped:false}));
        line.computeLineDistances();line.renderOrder=10;draftLayer.add(line)}
    rebuildEyeRoute();rebuildWaypointLabels();rebuildEdgePicker();$('draftCount').textContent=`${route.length} 点 · ${edges.length} 线`;updateRouteCheckButton();$('fit').disabled=!route.length;updateLibraryButtons();$('newRoute').disabled=!selectedMap()||checking;$('exportRoute').disabled=!route.length;invalidate()
}
$('newRoute').onclick=()=>{if(!selectedMap()||checking||overview||libraryBusy||!canReplaceRoute())return;applyDraft({waypoints:[],edges:[],loop:false});openedServerRoute=null;savedRouteShape=routeShape();resetRouteHistory();$('savedRoutes').value='';updateLibraryButtons();draftChanged();$('navigationHint').textContent='新路线已就绪，右键地面加点。'};
$('exportRoute').onclick=()=>{const url=URL.createObjectURL(new Blob([JSON.stringify(draftData(),null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download='route-draft.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)};
const paths=new T.Group();scene.add(paths);
const dist=(a,b)=>Math.hypot(...a.map((v,i)=>v-b[i]));
$('run').onclick=async()=>{
    if(recording)return;const segments=edges.map(([a,b])=>[route[a],route[b],`${a+1} → ${b+1}`]), region=$('region').value;checking=true;
    updateRouteCheckButton();$('newRoute').disabled=true;selectWaypoint(selectedWaypoint);$('result').replaceChildren();let ok=0;
    for(const child of [...paths.children]){paths.remove(child);child.geometry.dispose();child.material.dispose()}
    invalidate();
    for(const [i,[a,b,label]] of segments.entries()){
        let d;
        $('status').textContent=`查询 ${label}（${i+1}/${segments.length}）`;
        try{const r=await fetch('/preview-path?'+region,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify([a,b])});d=r.ok?await r.json():{error:'端点超出范围或坐标无效'}}catch{d={error:'查询连接失败'}}
        const pts=d.points,li=document.createElement('li');
        if(pts?.length>=2){ok++;drawLine(pts,'#4df89d',false,paths);const length=pts.slice(1).reduce((s,p,j)=>s+dist(pts[j],p),0),gap=Math.max(dist(a,pts[0]),dist(b,pts.at(-1)));li.textContent=`${label}：${length.toFixed(1)} 码（直线 ${dist(a,b).toFixed(1)} 码）；端点最大偏移 ${gap.toFixed(2)} 码`}
        else{drawLine([a,b],'#ff6767',true,paths);li.className='failed';li.textContent=`${label}：${d.error||'无路径'}`}
        $('result').append(li);invalidate();
    }
    $('status').textContent=`完成：${ok}/${segments.length} 段可寻路`;checking=false;updateRouteCheckButton();$('newRoute').disabled=!selectedMap();selectWaypoint(selectedWaypoint);
};
async function get(path){const r=await fetch(path);if(!r.ok)throw new Error(path);return r.json()}
let generation=0;
let spawnLoad=null;
function syncMonsterLayer(){
    const toggle=$('markers'),state=spawnLoad;
    monsterLayer.visible=toggle.checked;
    $('focusMonsters').disabled=!toggle.checked||!recordedMonsters.length;
    if(!toggle.checked||!state){$('monsterCount').textContent='怪点';invalidate();return}
    if(state.points!==null){
        if(!state.drawn){state.drawn=true;drawMonsterPoints(state.points)}
        else lastMonsterMode=null;
        toggle.title=`本区 ${state.points.length} 个${mapForRegion(state.region)==='winterspring'?'历史遭遇点':'服务器配置出生点'}（非实时）`;
        if(!state.points.length)$('monsterCount').textContent=overview?'怪点 0 · NPC 0（100 码内）':'怪点 0 · NPC 0';
        invalidate();return;
    }
    $('monsterCount').textContent='怪点加载中…';
    if(state.pending)return;
    state.pending=true;
    get('/preview-spawns?'+state.region).then(points=>{
        if(spawnLoad!==state)return;
        state.points=points;state.pending=false;syncMonsterLayer();
    }).catch(()=>{
        if(spawnLoad!==state)return;
        state.pending=false;
        if(toggle.checked){$('monsterCount').textContent='怪点读取失败';toggle.title='关闭后重新开启可重试'}
    });
}
function unload(group){for(const mesh of [...group.children]){mesh.geometry.dispose();mesh.material.dispose();mesh.dispose?.();group.remove(mesh)}}
function loadRegion(){const region=$('region').value,token=++generation;clearOverlay();unload(terrainGroup);unload(modelGroup);unload(monsterLayer);$('status').textContent='载入地形…';$('modelStatus').textContent='';
    collisionReady=false;
    recordedMonsters=[];spawnLoad=region?{region,points:null,pending:false,drawn:false}:null;
    $('markers').disabled=!region;$('markers').title='开启后加载怪点';syncMonsterLayer();
    finishWaypointDrag();
    closeRouteMenu();cancelMenuLink();
    loadedBounds=null;
    updateRouteCheckButton();
    if(!region){$('status').textContent='请选择地图区域';$('modelStatus').textContent='';return}
    get('/preview-terrain?'+region).then(d=>{if(token!==generation)return;terrainMesh(d);refreshOverlay();const x=d.x+(d.rows.length-1)*d.step/2,y=d.y+(d.rows[0].length-1)*d.step/2;loadedBounds=[d.x,2*x-d.x,d.y,2*y-d.y];regionCenter=world([x,y,d.rows[Math.floor(d.rows.length/2)][Math.floor(d.rows[0].length/2)]?.[0]??0]);regionSpan=Math.max(d.rows.length,d.rows[0].length)*d.step;if(route.length)$('fit').click();else view();$('status').textContent=`采样 ${d.step} 码`;updateRouteCheckButton();invalidate()}).catch(()=>{if(token===generation)$('status').textContent='地形载入失败'});
    get('/preview-obstacles?'+region).then(d=>{if(token===generation){collisionMeshes(d);collisionReady=true;invalidate()}}).catch(()=>{if(token===generation)$('modelStatus').textContent='碰撞模型载入失败'});
}
const regionSelect=$('region'),continentSelect=$('continent'),zoneSelect=$('zone');
const easternMaps=new Set(['stranglethorn','duskwood','westfall','western-plaguelands','elwynn','stormwind']);
const continentForMap=map=>easternMaps.has(map)?'eastern':'kalimdor';
const regionOptions=[...regionSelect.options].filter(o=>mapForRegion(o.value)).map(o=>[o.value,o.textContent]);
function fillSelect(select,placeholder,options,value=''){
    select.replaceChildren(new Option(placeholder,''),...options.map(([key,label])=>new Option(label,key)));
    select.value=options.some(([key])=>key===value)?value:'';
}
function setMapSelectors(continent='',map='',region=''){
    continentSelect.value=continent;
    fillSelect(zoneSelect,'选择地图',Object.entries(mapNames).filter(([key])=>continentForMap(key)===continent),map);
    zoneSelect.disabled=!continent;
    fillSelect(regionSelect,'选择视图',regionOptions.filter(([key])=>mapForRegion(key)===zoneSelect.value).map(([key,label])=>[
        key,key==='stranglethorn'?'总览':key==='stranglethorn-north'?'北荆棘谷 · 高清细览':label,
    ]),region);
    regionSelect.disabled=!zoneSelect.value;
}
const initialMap=mapForRegion(area);
setMapSelectors(initialMap?continentForMap(initialMap):'',initialMap||'',area);
let previousRegion=regionSelect.value;
$('markers').checked=false;
function changeMapSelection(continent,map,region){
    const restore=()=>{const prior=mapForRegion(previousRegion);setMapSelectors(prior?continentForMap(prior):'',prior||'',previousRegion)};
    if(checking||overview||libraryBusy){restore();return}
    if(mapForRegion(region)!==mapForRegion(previousRegion)&&!canReplaceRoute()){restore();return}
    setMapSelectors(continent,map,region);
    if(mapForRegion(previousRegion)!==selectedMap()){
        applyDraft({waypoints:[],loop:false,edges:[]});openedServerRoute=null;savedRouteShape=routeShape();undoStack.length=redoStack.length=0;unload(paths);$('result').replaceChildren();$('saveStatus').textContent='';refreshNamed();loadServerRoutes();
    }
    previousRegion=regionSelect.value;currentSnapshot=JSON.stringify(draftData());refreshDraft();loadRegion();
}
continentSelect.onchange=()=>changeMapSelection(continentSelect.value,'','');
zoneSelect.onchange=()=>{
    const map=zoneSelect.value,views=regionOptions.filter(([key])=>mapForRegion(key)===map);
    changeMapSelection(continentSelect.value,map,views.length===1?views[0][0]:'');
};
regionSelect.onchange=()=>changeMapSelection(continentSelect.value,zoneSelect.value,regionSelect.value);
savedRouteShape=routeShape();currentSnapshot=JSON.stringify(draftData());refreshNamed();refreshDraft();loadRegion();loadServerRoutes();
