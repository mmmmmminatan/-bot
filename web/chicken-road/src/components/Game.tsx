import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { CircleHelp, Tractor, Zap, Trophy, Maximize2 } from 'lucide-react';

type Currency = 'MTC' | 'OWO';
type Phase = 'IDLE' | 'PLAYING' | 'CRASHED' | 'WIN';
const fmt = (n: number) => Math.max(0, Math.floor(Number(n) || 0)).toLocaleString();

export default function Game() {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [currency, setCurrency] = useState<Currency>('MTC');
  const [balance, setBalance] = useState(0);
  const [bet, setBet] = useState(100);
  const [steps, setSteps] = useState(0);
  const [phase, setPhase] = useState<Phase>('IDLE');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('通貨とBETを選んでゲーム開始！');
  const [win, setWin] = useState<number | null>(null);
  const [difficulty, setDifficulty] = useState('Medium');
  const animation = useRef({ chickenX: 65, targetX: 65, scroll: 0, tick: 0 });

  const multiplier = Number((1 + steps * 0.22).toFixed(2));

  const api = useCallback(async (path: string, body?: Record<string, unknown>) => {
    const response = await fetch(path, {
      method: body ? 'POST' : 'GET',
      credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.message || (data.error === 'login_required' ? 'Discord連携が必要だよ。' : '通信エラーが発生したよ。'));
    }
    return data;
  }, []);

  const refresh = useCallback(async (selected: Currency) => {
    const data = await api('/api/chicken/state?currency=' + selected);
    setBalance(data.balance);
    if (data.active) {
      setCurrency(data.active.currency);
      setBet(data.active.bet);
      setSteps(data.active.steps);
      setPhase('PLAYING');
      setMessage('ゲーム再開！安全に進んでね。');
    } else {
      setPhase('IDLE');
      setSteps(0);
    }
  }, [api]);

  useEffect(() => {
    refresh(currency).catch(error => setMessage(error.message));
  }, []);

  const start = async () => {
    if (busy) return;
    setBusy(true);
    setWin(null);
    try {
      const data = await api('/api/chicken/start', { bet, currency });
      setBalance(data.balance);
      setSteps(0);
      setPhase('PLAYING');
      animation.current.chickenX = 65;
      animation.current.targetX = 65;
      animation.current.scroll = 0;
      setMessage('スタート！1歩ずつ安全に進もう。');
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'ゲームを開始できなかったよ。');
    } finally {
      setBusy(false);
    }
  };

  const cashout = async () => {
    if (busy || phase !== 'PLAYING' || steps < 1) return;
    setBusy(true);
    try {
      const data = await api('/api/chicken/cashout', {});
      setBalance(data.balance);
      setWin(data.payout);
      setPhase('IDLE');
      setSteps(0);
      setMessage('キャッシュアウト成功！');
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '精算に失敗したよ。');
    } finally {
      setBusy(false);
    }
  };

  const cross = async () => {
    if (busy || phase !== 'PLAYING') return;
    setBusy(true);
    try {
      const data = await api('/api/chicken/step', {});
      setBalance(data.balance);
      setSteps(data.steps);
      animation.current.targetX = 65 + data.steps * 120;
      if (data.crashed) {
        setPhase('CRASHED');
        setMessage('車にぶつかった！このラウンドは終了。');
      } else if (data.steps >= 9) {
        const result = await api('/api/chicken/cashout', {});
        setBalance(result.balance);
        setWin(result.payout);
        setPhase('WIN');
        setMessage('ゴール到達！クリア！');
      } else {
        setMessage('セーフ！次のレーンに進めるよ。');
      }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '進行に失敗したよ。');
      refresh(currency).catch(() => undefined);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;
    let raf = 0;
    const draw = () => {
      const state = animation.current;
      state.chickenX += (state.targetX - state.chickenX) * 0.14;
      state.scroll += (Math.max(0, state.chickenX - 310) - state.scroll) * 0.1;
      state.tick += 1;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.save();
      ctx.translate(-state.scroll, 0);

      ctx.fillStyle = '#454c3f';
      ctx.fillRect(-900, 0, 1150, 675);
      ctx.fillStyle = '#59634c';
      for (let x = -850; x < 260; x += 70) for (let y = 15; y < 675; y += 85) ctx.fillRect(x, y, 45, 55);
      for (const [x, y] of [[-40,90],[70,220],[-20,390],[70,560]] as number[][]) {
        ctx.fillStyle = '#28372c'; ctx.beginPath(); ctx.arc(x, y, 38, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = '#526b46'; ctx.beginPath(); ctx.arc(x-8, y-8, 25, 0, Math.PI * 2); ctx.fill();
      }

      ctx.fillStyle = '#2a2e35';
      ctx.fillRect(250, 0, 1900, 675);
      ctx.strokeStyle = 'rgba(255,255,255,.18)';
      ctx.lineWidth = 4;
      ctx.setLineDash([28, 28]);
      for (let i = 0; i <= 12; i++) {
        ctx.beginPath(); ctx.moveTo(250 + i * 150, 0); ctx.lineTo(250 + i * 150, 675); ctx.stroke();
      }
      ctx.setLineDash([]);
      ctx.strokeStyle = 'rgba(255,255,255,.42)'; ctx.lineWidth = 7;
      ctx.beginPath(); ctx.moveTo(250, 0); ctx.lineTo(250, 675); ctx.stroke();

      for (let i = 1; i <= 9; i++) {
        const x = 325 + (i - 1) * 150;
        ctx.strokeStyle = i <= steps ? '#ffb800' : 'rgba(255,255,255,.18)';
        ctx.lineWidth = 3;
        ctx.beginPath(); ctx.arc(x, 337, 54, 0, Math.PI * 2); ctx.stroke();
        ctx.fillStyle = i <= steps ? '#ffb800' : 'rgba(255,255,255,.6)';
        ctx.font = 'bold 22px Inter, sans-serif'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
        ctx.fillText((1 + i * .22).toFixed(2) + 'x', x, 337);
      }

      if (phase === 'PLAYING') {
        for (let i = 0; i < 4; i++) {
          const x = 380 + i * 310;
          const y = 85 + ((state.tick * (i % 2 ? 2.2 : 1.5) + i * 125) % 500);
          const colors = ['#d68910', '#2e86c1', '#c0392b', '#7d3c98'];
          ctx.fillStyle = colors[i]; ctx.beginPath(); ctx.roundRect(x - 38, y - 65, 76, 130, 13); ctx.fill();
          ctx.fillStyle = '#a9cce3'; ctx.fillRect(x - 27, y - 48, 54, 26); ctx.fillRect(x - 27, y + 22, 54, 18);
          ctx.fillStyle = '#f4f4f4'; ctx.fillRect(x - 29, y + 54, 12, 5); ctx.fillRect(x + 17, y + 54, 12, 5);
        }
      }

      const x = state.chickenX;
      const y = 337 - (Math.abs(Math.sin(state.tick * .13)) * (phase === 'PLAYING' ? 7 : 0));
      ctx.fillStyle = 'rgba(0,0,0,.25)'; ctx.beginPath(); ctx.ellipse(x, 400, 36, 13, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#fff'; ctx.beginPath(); ctx.ellipse(x, y, 43, 38, 0, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(x + 31, y - 23, 24, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#ff4d4d'; ctx.beginPath(); ctx.arc(x + 23, y - 51, 9, 0, Math.PI * 2); ctx.arc(x + 36, y - 48, 7, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#111'; ctx.beginPath(); ctx.arc(x + 43, y - 27, 4, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#ff9900'; ctx.beginPath(); ctx.moveTo(x + 53, y - 22); ctx.lineTo(x + 72, y - 16); ctx.lineTo(x + 53, y - 10); ctx.closePath(); ctx.fill();
      ctx.strokeStyle = '#ff9900'; ctx.lineWidth = 6; ctx.lineCap = 'round';
      ctx.beginPath(); ctx.moveTo(x - 10, y + 31); ctx.lineTo(x - 13, y + 61); ctx.moveTo(x + 13, y + 31); ctx.lineTo(x + 17, y + 61); ctx.stroke();
      ctx.restore();
      raf = requestAnimationFrame(draw);
    };
    draw();
    return () => cancelAnimationFrame(raf);
  }, [steps, phase]);

  return (
    <div className="min-h-screen w-full bg-[#0D1017] px-3 py-4 text-white md:px-8 md:py-8">
      <div className="mx-auto flex w-full max-w-6xl flex-col gap-5">
        <header className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-white/10 bg-[#151921] p-4 shadow-lg">
          <div className="flex items-center gap-3">
            <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-[#FFB800] text-black"><Tractor size={25} /></div>
            <div><div className="text-xl font-black tracking-tight">CHICKEN ROAD</div><div className="text-[10px] font-bold tracking-widest text-white/40">MR · VIRTUAL SCORE GAME</div></div>
          </div>
          <div className="flex items-center gap-4">
            <div className="flex rounded-full border border-white/10 bg-[#0D1017] p-1">
              {(['MTC', 'OWO'] as Currency[]).map(c => <button key={c} disabled={phase === 'PLAYING' || busy} onClick={() => { setCurrency(c); setWin(null); refresh(c).catch(e => setMessage(e.message)); }} className={'rounded-full px-4 py-2 text-xs font-black ' + (currency === c ? 'bg-[#FFB800] text-black' : 'text-white/55')}>{c}</button>)}
            </div>
            <div className="text-right"><div className="text-[10px] font-bold text-white/40">BALANCE · {currency}</div><div className="text-xl font-black text-[#FFB800]">{fmt(balance)}</div></div>
          </div>
        </header>

        <main className="grid grid-cols-1 gap-5 lg:grid-cols-[1fr_310px]">
          <section className="flex min-w-0 flex-col gap-4">
            <div className="relative overflow-hidden rounded-3xl border border-white/10 bg-[#151921] shadow-2xl">
              <canvas ref={canvasRef} width={1200} height={675} className="block aspect-video w-full" />
              <div className="absolute left-3 top-3 flex gap-2 sm:left-6 sm:top-6">
                <div className="rounded-xl border border-white/10 bg-black/65 px-3 py-2"><div className="text-[9px] text-white/50">MULTIPLIER</div><b className="text-xl text-[#FFB800]">{multiplier.toFixed(2)}x</b></div>
                <div className="rounded-xl border border-white/10 bg-black/65 px-3 py-2"><div className="text-[9px] text-white/50">LANES</div><b className="text-xl">{steps}/9</b></div>
              </div>
              <AnimatePresence>
                {(phase === 'CRASHED' || phase === 'WIN') && <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="absolute inset-0 flex flex-col items-center justify-center bg-black/65 p-4 text-center backdrop-blur-sm">
                  {phase === 'WIN' ? <Trophy size={54} className="text-[#FFB800]" /> : <Zap size={54} className="text-red-400" />}
                  <b className={'mt-3 text-3xl font-black sm:text-5xl ' + (phase === 'WIN' ? 'text-[#FFB800]' : 'text-red-300')}>{phase === 'WIN' ? 'GOAL!' : 'GAME OVER'}</b>
                  <span className="mt-2 text-sm text-white/70">{phase === 'WIN' ? '9レーン突破！' : '今回はここで終了！'}</span>
                  <button onClick={start} disabled={busy} className="mt-5 rounded-xl bg-[#FFB800] px-8 py-3 font-black text-black">{busy ? 'WAIT…' : 'もう一度プレイ'}</button>
                </motion.div>}
              </AnimatePresence>
              <button title="ゲームをリセット" onClick={() => { if (phase !== 'PLAYING') { setSteps(0); setWin(null); setPhase('IDLE'); } }} className="absolute right-3 top-3 rounded-xl bg-black/55 p-2 text-white/70 hover:text-white"><Maximize2 size={18} /></button>
            </div>

            <div className="rounded-2xl border border-white/10 bg-[#151921] p-4 sm:p-5">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div><label className="mb-2 block text-xs font-black tracking-widest text-white/45">BET AMOUNT · {currency}</label>
                  <div className="flex flex-wrap gap-2">{[100, 500, 1000, 5000].map(n => <button key={n} disabled={phase === 'PLAYING' || busy} onClick={() => setBet(n)} className={'rounded-lg px-3 py-2 text-sm font-bold ' + (bet === n ? 'bg-[#FFB800] text-black' : 'bg-white/10 text-white')}>{fmt(n)}</button>)}</div>
                  <input type="number" min="1" max="1000000" value={bet} disabled={phase === 'PLAYING' || busy} onChange={e => setBet(Math.max(1, Math.min(1000000, Number(e.target.value) || 1)))} className="mt-3 w-full rounded-xl border border-white/10 bg-[#0D1017] p-3 font-bold outline-none focus:border-[#FFB800]" />
                </div>
                <div><label className="mb-2 block text-xs font-black tracking-widest text-white/45">DIFFICULTY</label>
                  <select value={difficulty} onChange={e => setDifficulty(e.target.value)} disabled={phase === 'PLAYING' || busy} className="w-full rounded-xl border border-white/10 bg-[#0D1017] p-3 font-bold text-white outline-none"><option>Low</option><option>Medium</option><option>High</option><option>Extreme</option></select>
                  <p className="mt-2 text-xs text-white/40">成功するたびに倍率が上がるよ。</p>
                </div>
              </div>
              <div className="mt-4 grid grid-cols-2 gap-3">
                {phase !== 'PLAYING' ? <button disabled={busy} onClick={start} className="col-span-2 rounded-xl bg-gradient-to-r from-[#FFB800] to-[#f19b28] py-4 text-lg font-black text-black">{busy ? 'WAIT…' : 'START GAME'}</button> : <>
                  <button disabled={busy} onClick={cross} className="rounded-xl bg-gradient-to-r from-[#FFB800] to-[#f19b28] py-4 font-black text-black">{busy ? 'WAIT…' : '1歩進む'}</button>
                  <button disabled={busy || steps < 1} onClick={cashout} className="rounded-xl bg-gradient-to-r from-[#35c98d] to-[#208d65] py-4 font-black text-white">キャッシュアウト</button>
                </>}
              </div>
              <p className="mt-3 min-h-5 text-center text-sm text-white/60">{message}</p>
            </div>
          </section>

          <aside className="flex flex-col gap-4">
            <div className="rounded-3xl border border-white/10 bg-gradient-to-br from-[#151921] to-[#1a1f29] p-6">
              <h2 className="mb-5 text-xs font-black tracking-widest text-[#FFB800]">GAME STATUS</h2>
              <div className="space-y-4 text-sm">
                <div className="flex justify-between"><span className="text-white/45">BET</span><b>{fmt(bet)} {currency}</b></div>
                <div className="flex justify-between"><span className="text-white/45">ROADS CROSSED</span><b>{steps}/9</b></div>
                <div className="flex justify-between"><span className="text-white/45">MULTIPLIER</span><b className="text-[#FFB800]">{multiplier.toFixed(2)}x</b></div>
                {win !== null && <div className="flex justify-between"><span className="text-white/45">WIN</span><b className="text-[#35c98d]">+{fmt(win)} {currency}</b></div>}
              </div>
            </div>
            <div className="rounded-3xl border border-white/10 bg-[#151921] p-6">
              <div className="mb-4 flex items-center gap-2 text-white/70"><CircleHelp size={18} /><b className="text-xs tracking-widest">HOW TO PLAY</b></div>
              <ol className="list-decimal space-y-3 pl-4 text-xs leading-relaxed text-white/50">
                <li>MTCまたはOWOのゲーム内スコアを選択。</li><li>BETを設定してSTART GAME。</li><li>「1歩進む」で次のレーンへ。</li><li>車を避けると倍率が上がるよ。</li><li>好きなタイミングでキャッシュアウト。9レーン到達でクリア！</li>
              </ol>
            </div>
            <div className="rounded-2xl border border-[#FFB800]/15 bg-[#FFB800]/5 p-4 text-xs leading-relaxed text-white/45">これはゲーム内スコアのみを使うデモゲームです。現実のお金・決済・換金には対応していません。</div>
          </aside>
        </main>
      </div>
    </div>
  );
}
