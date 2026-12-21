// Post-selection evidence from the game raster, never from names, slots or map files.
// Coordinates here are RA2 HUD pixels. The browser may have scaled the canvas.
export function indicators({data,info}, bounds, objects) {
  const {width, height, channels} = info;
  const sx = bounds.width / 1024, sy = bounds.height / 768;
  if (channels !== 3 || Math.abs(sx - sy) > .002 || sx < .8) throw Error('Unsupported HUD raster');
  const offset = (x,y) => 3 * (x + y*width);
  const white = (x,y,bright=false) => {
    const i=offset(x,y), a=data[i], b=data[i+1], c=data[i+2];
    return Math.min(a,b,c) >= (bright ? 236 : Math.max(120,Math.max(a,b,c)*.68));
  };
  const fill = (x,y) => {
    const i=offset(x,y), [r,g,b]=[data[i],data[i+1],data[i+2]];
    return Math.max(r,g)>137 && b<Math.max(r,g)-65 && (Math.abs(g-r)>40 || Math.min(r,g)>130);
  };
  const count = (n, pred) => {
    let hits=0;
    for (let i=0;i<n;i++) if (pred(i)) hits++;
    return hits;
  };
  function score(x,y,w,h) {
    if (x<0 || y<0 || x+w>width || y+h>height || !white(x,y) || !white(x,y+h-1)) return 0;
    const border = (j,b=false)=>count(w,i=>white(x+i,j,b));
    if (Math.max(border(y,true),border(y+h-1,true))<w*.75 ||
        Math.min(border(y),border(y+h-1))<w*.76 ||
        [x,x+w-1].some(u=>count(h,i=>white(u,y+i))<h*.6)) return 0;
    let hits=0;
    for (let i=1;i<h-1;i++) hits+=count(w-2,j=>fill(x+1+j,y+i));
    return hits/((w-2)*(h-2));
  }
  const marks=new Map();
  for (const e of objects) {
    if (!e.screen || !['vehicle','infantry','aircraft'].includes(e.kind)) continue;
    const footX=bounds.x+sx*e.screen.x, footY=bounds.y+sy*e.screen.y;
    const small=e.kind==='infantry';
    const y0=Math.round(footY-(small?25:34)*sy);
    let best=0;
    for (const nominal of small?[17]:[25,33]) {
      const x0=Math.round(footX-((nominal-1)/2)*sx);
      const dy=small?4:12;
      for (let y=y0-dy;y<=y0+dy;y++) for (let x=x0-4;x<=x0+5;x++) {
        if (!white(x,y)) continue;
        for(let w=Math.round(nominal*sx)-1;w<=Math.round(nominal*sx)+1;w++) {
          for(let h=Math.max(3,Math.round(4*sy)-1);h<=Math.round(4*sy)+1;h++) {
            const value=score(x,y,w,h);
            if(value>best) {
              best=value;
              marks.set(e.id,{x,y,w,h});
            }
          }
        }
      }
    }
  }
  return marks;
}

export function verifySelection(ids, marks) {
  if (!ids.length || ids.length!==marks.size || !ids.every(id=>marks.has(id))) return false;
  // One bar under two candidate IDs is ambiguous, not a double confirmation.
  const rects=[...marks.values()];
  return !rects.some((a,i)=>rects.slice(0,i).some(b=>
    Math.abs(a.x-b.x)<Math.min(a.w,b.w)/2 && Math.abs(a.y-b.y)<Math.min(a.h,b.h)));
}
