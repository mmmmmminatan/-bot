import React, { useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { CircleHelp, Tractor, Trophy, Zap } from 'lucide-react';

type Phase = 'READY' | 'PLAYING' | 'CRASHED' | 'CLEAR';
const LANES = 9;

export default function Game() {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [phase, setPhase] = useState<Phase>('READY');
  const [step, setStep] = useState(0);
  const [score, setScore] = useState(0);
  const [best, setBest] = useState(0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('STARTを押して道路を渡ろう！');
  const [difficulty, setDifficulty] = useState<'Easy'|'Normal'|'Hard'>('Normal');
  const world = useRef({ chickenX: 65, targetX: 65, scroll: 0, tick: 0, cars: [] as {lane:number,phase:number,speed:number,color:string}[] });

  const start = () => {
    world.current = {
      chickenX: 65, targetX: 65, scroll: 0, tick: 0,
      cars: Array.from({length: 9}, (_, lane) => ({
        lane,
        phase: Math.random() * Math.PI * 2,
        speed: 0.018 + Math.random() * 0.014,
        color: ['#d68910','#2e86c1','#c0392b','#7d3c98'][lane % 4],
      })),
    };
    setStep(0);
    setScore(0);
    setPhase('PLAYING');
    setMessage('車の動きを見て、タイミングよく1歩進もう！');
  };

  const move = () => {
    if (phase !== 'PLAYING' || busy) return;
    setBusy(true);
    const next = step + 1;
    const car = world.current.cars[step];
    const t = world.current.tick;
    const carY = Math.sin(t * car.speed + car.phase) * 240 + 337;
    const hit = Math.abs(carY - 337) < (difficulty === 'Easy' ? 34 : difficulty === 'Hard' ? 86 : 58);
    if (hit) {
      setPhase('CRASHED');
      setMessage('車が通過中だった！タイミングを見て再挑戦しよう。');
      setBest(v => Math.max(v, score));
    } else {
      const gained = 10;
      setStep(next);
      setScore(v => v + gained);
      world.current.targetX = 65 + next * 120;
      if (next >= LANES) {
        setPhase('CLEAR');
        setScore(v => v + 100);
        setBest(v => Math.max(v, score + 100 + gained));
        setMessage('ゴール！道路を渡りきったよ！');
      } else {
        setMessage('セーフ！次のレーンへ進もう。');
      }
    }
    window.setTimeout(() => setBusy(false), 180);
  };

  useEffect(() => {
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;
    let raf = 0;
    const draw = () => {
      const state = world.current;
      state.tick += 1;
      state.chickenX += (state.targetX - state.chickenX) * 0.14;
      state.scroll += (Math.max(0, state.chickenX - 310) - state.scroll) * 0.1;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.save();
      ctx.translate(-state.scroll, 0);

      ctx.fillStyle = '#454c3f'; ctx.fillRect(-900, 0, 1150, 675);
      ctx.fillStyle = '#59634c';
      for (let x = -850; x < 260; x += 70) for (let y = 15; y < 675; y += 85) ctx.fillRect(x, y, 45, 55);
      for (const [x,y] of [[-40,90],[70,220],[-20,390],[70,560]] as number[][]) {
        ctx.fillStyle = '#28372c'; ctx.beginPath(); ctx.arc(x,y,38,0,Math.PI*2); ctx.fill();
        ctx.fillStyle = '#526b46'; ctx.beginPath(); ctx.arc(x-8,y-8,25,0,Math.PI*2); ctx.fill();
      }
      ctx.fillStyle = '#2a2e35'; ctx.fillRect(250,0,1900,675);
      ctx.strokeStyle = 'rgba(255,255,255,.2)'; ctx.lineWidth = 4; ctx.setLineDash([28,28]);
      for (let i=0;i<=12;i++){ctx.beginPath();ctx.moveTo(250+i*150,0);ctx.lineTo(250+i*150,675);ctx.stroke();}
      ctx.setLineDash([]);
      ctx.strokeStyle='rgba(255,255,255,.4)';ctx.lineWidth=7;ctx.beginPath();ctx.moveTo(250,0);ctx.lineTo(250,675);ctx.stroke();

      for(let i=0;i<LANES;i++){
        const x=325+i*150;
        ctx.strokeStyle=i<step?'#ffb800':'rgba(255,255,255,.16)';ctx.lineWidth=3;
        ctx.beginPath();ctx.arc(x,337,50,0,Math.PI*2);ctx.stroke();
        ctx.fillStyle=i<step?'#ffb800':'rgba(255,255,255,.65)';
        ctx.font='bold 22px Inter,sans-serif';ctx.textAlign='center';ctx.textBaseline='middle';
        ctx.fillText(String(i+1),x,337);
        const car=state.cars[i] || {phase:i*1.3,speed:.02,color:'#d68910'};
        const y=Math.sin(state.tick*car.speed+car.phase)*240+337;
        ctx.fillStyle=car.color;ctx.beginPath();ctx.roundRect(x-34,y-58,68,116,13);ctx.fill();
        ctx.fillStyle='#a9cce3';ctx.fillRect(x-24,y-43,48,22);ctx.fillRect(x-24,y+22,48,16);
        ctx.fillStyle='#f4f4f4';ctx.fillRect(x-26,y+49,11,5);ctx.fillRect(x+15,y+49,11,5);
      }

      const x=state.chickenX, y=337-Math.abs(Math.sin(state.tick*.13))*5;
      ctx.fillStyle='rgba(0,0,0,.25)';ctx.beginPath();ctx.ellipse(x,400,36,13,0,0,Math.PI*2);ctx.fill();
      ctx.fillStyle='#fff';ctx.beginPath();ctx.ellipse(x,y,43,38,0,0,Math.PI*2);ctx.fill();
      ctx.beginPath();ctx.arc(x+31,y-23,24,0,Math.PI*2);ctx.fill();
      ctx.fillStyle='#ff4d4d';ctx.beginPath();ctx.arc(x+23,y-51,9,0,Math.PI*2);ctx.arc(x+36,y-48,7,0,Math.PI*2);ctx.fill();
      ctx.fillStyle='#111';ctx.beginPath();ctx.arc(x+43,y-27,4,0,Math.PI*2);ctx.fill();
      ctx.fillStyle='#ff9900';ctx.beginPath();ctx.moveTo(x+53,y-22);ctx.lineTo(x+72,y-16);ctx.lineTo(x+53,y-10);ctx.closePath();ctx.fill();
      ctx.strokeStyle='#ff9900';ctx.lineWidth=6;ctx.lineCap='round';ctx.beginPath();ctx.moveTo(x-10,y+31);ctx.lineTo(x-13,y+61);ctx.moveTo(x+13,y+31);ctx.lineTo(x+17,y+61);ctx.stroke();
      ctx.restore();
      raf=requestAnimationFrame(draw);
    };
    draw();
    return ()=>cancelAnimationFrame(raf);
  }, [step, phase]);

  return (
    <div className="min-h-screen w-full bg-[#0D1017] px-3 py-4 text-white md:px-8 md:py-8">
      <div className="mx-auto flex w-full max-w-6xl flex-col gap-5">
        <header className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-white/10 bg-[#151921] p-4 shadow-lg">
          <div className="flex items-center gap-3"><div className="flex h-11 w-11 items-center justify-center rounded-xl bg-[#FFB800] text-black"><Tractor size={25}/></div><div><div className="text-xl font-black tracking-tight">CHICKEN ROAD</div><div className="text-[10px] font-bold tracking-widest text-white/40">MR · ARCADE GAME</div></div></div>
          <div className="flex gap-5 text-right"><div><div className="text-[10px] font-bold text-white/40">SCORE</div><div className="text-xl font-black text-[#FFB800]">{score.toLocaleString()}</div></div><div><div className="text-[10px] font-bold text-white/40">BEST</div><div className="text-xl font-black">{best.toLocaleString()}</div></div></div>
        </header>
        <main className="grid grid-cols-1 gap-5 lg:grid-cols-[1fr_300px]">
          <section className="flex min-w-0 flex-col gap-4">
            <div className="relative overflow-hidden rounded-3xl border border-white/10 bg-[#151921] shadow-2xl">
              <canvas ref={canvasRef} width={1200} height={675} className="block aspect-video w-full"/>
              <div className="absolute left-3 top-3 flex gap-2 sm:left-6 sm:top-6"><div className="rounded-xl border border-white/10 bg-black/65 px-3 py-2"><div className="text-[9px] text-white/50">LANES</div><b className="text-xl text-[#FFB800]">{step}/{LANES}</b></div><div className="rounded-xl border border-white/10 bg-black/65 px-3 py-2"><div className="text-[9px] text-white/50">SCORE</div><b className="text-xl">{score}</b></div></div>
              <AnimatePresence>{(phase==='CRASHED'||phase==='CLEAR')&&<motion.div initial={{opacity:0}} animate={{opacity:1}} className="absolute inset-0 flex flex-col items-center justify-center bg-black/65 p-4 text-center backdrop-blur-sm">{phase==='CLEAR'?<Trophy size={54} className="text-[#FFB800]"/>:<Zap size={54} className="text-red-400"/>}<b className={'mt-3 text-3xl font-black sm:text-5xl '+(phase==='CLEAR'?'text-[#FFB800]':'text-red-300')}>{phase==='CLEAR'?'GOAL!':'GAME OVER'}</b><span className="mt-2 text-sm text-white/70">{phase==='CLEAR'?'道路を渡りきったよ！':'車が通り過ぎるタイミングを見てね。'}</span><button onClick={start} className="mt-5 rounded-xl bg-[#FFB800] px-8 py-3 font-black text-black">もう一度プレイ</button></motion.div>}</AnimatePresence>
            </div>
            <div className="rounded-2xl border border-white/10 bg-[#151921] p-4 sm:p-5">
              <div className="mb-4"><label className="mb-2 block text-xs font-black tracking-widest text-white/45">DIFFICULTY</label><select value={difficulty} onChange={e=>setDifficulty(e.target.value as typeof difficulty)} disabled={phase==='PLAYING'} className="w-full rounded-xl border border-white/10 bg-[#0D1017] p-3 font-bold text-white outline-none"><option value="Easy">Easy</option><option value="Normal">Normal</option><option value="Hard">Hard</option></select></div>
              {phase==='PLAYING'?<button onClick={move} disabled={busy} className="w-full rounded-xl bg-gradient-to-r from-[#FFB800] to-[#f19b28] py-4 text-lg font-black text-black">{busy?'WAIT…':'1歩進む'}</button>:<button onClick={start} className="w-full rounded-xl bg-gradient-to-r from-[#FFB800] to-[#f19b28] py-4 text-lg font-black text-black">START GAME</button>}
              <p className="mt-3 min-h-5 text-center text-sm text-white/60">{message}</p>
            </div>
          </section>
          <aside className="flex flex-col gap-4">
            <div className="rounded-3xl border border-white/10 bg-gradient-to-br from-[#151921] to-[#1a1f29] p-6"><h2 className="mb-5 text-xs font-black tracking-widest text-[#FFB800]">GAME STATUS</h2><div className="space-y-4 text-sm"><div className="flex justify-between"><span className="text-white/45">SCORE</span><b>{score}</b></div><div className="flex justify-between"><span className="text-white/45">LANES</span><b>{step}/{LANES}</b></div><div className="flex justify-between"><span className="text-white/45">BEST</span><b className="text-[#FFB800]">{best}</b></div></div></div>
            <div className="rounded-3xl border border-white/10 bg-[#151921] p-6"><div className="mb-4 flex items-center gap-2 text-white/70"><CircleHelp size={18}/><b className="text-xs tracking-widest">HOW TO PLAY</b></div><ol className="list-decimal space-y-3 pl-4 text-xs leading-relaxed text-white/50"><li>START GAMEでゲーム開始。</li><li>道路を走る車の動きをよく見よう。</li><li>安全なタイミングで「1歩進む」を押す。</li><li>1レーン進むごとに10点獲得。</li><li>9レーン渡りきるとボーナス100点！</li></ol></div>
            <div className="rounded-2xl border border-[#FFB800]/15 bg-[#FFB800]/5 p-4 text-xs leading-relaxed text-white/45">スコアだけで遊ぶアーケード版です。BET・通貨・キャッシュアウト機能はありません。</div>
          </aside>
        </main>
      </div>
    </div>
  );
}
