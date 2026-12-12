import React, { useEffect, useRef, useState, useCallback, useMemo } from 'react';
import { motion, AnimatePresence } from 'motion/react';
import { 
  Trophy, 
  Maximize2, 
  ChevronDown, 
  Info,
  CircleHelp,
  Tractor,
  Zap
} from 'lucide-react';
import { 
  WIDTH, HEIGHT, GRID_SIZE, COLORS, ROWS, COLS 
} from '../constants';

type GameState = 'IDLE' | 'PLAYING' | 'CRASHED' | 'WIN';
type Difficulty = 'Low' | 'Medium' | 'High' | 'Extreme';

const CAR_STYLES = [
  { color: '#D68910', width: 80, height: 140 }, // Orange
  { color: '#D35400', width: 90, height: 160 }, // Burnt Orange (Truck-ish)
  { color: '#2E86C1', width: 75, height: 130 }, // Blue
  { color: '#C0392B', width: 85, height: 145 }, // Red
  { color: '#7D3C98', width: 80, height: 135 }, // Purple
];

const MULTIPLIERS = {
  Low: [1.01, 1.05, 1.12, 1.25, 1.45, 1.80, 2.30, 3.10, 4.50],
  Medium: [1.02, 1.15, 1.35, 1.70, 2.20, 3.00, 4.20, 6.00, 9.00],
  High: [1.05, 1.30, 1.80, 2.60, 3.80, 5.80, 9.00, 15.00, 25.00],
  Extreme: [1.10, 1.60, 2.80, 5.00, 9.00, 18.00, 35.00, 75.00, 250.0]
};

const Game: React.FC = () => {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [gameState, setGameState] = useState<GameState>('IDLE');
  const [difficulty, setDifficulty] = useState<Difficulty>('Medium');
  const [balance, setBalance] = useState(9996.00);
  const [bet, setBet] = useState(4.00);
  const [currentStep, setCurrentStep] = useState(0); // 0 to 9
  const [isPractice, setIsPractice] = useState(true);
  const [showGameOver, setShowGameOver] = useState(false);

  // Game assets and persistent state
  const stateRef = useRef({
    chickenX: 125, // Sidewalk center
    targetX: 125,
    cameraScroll: 0,
    startTime: 0,
    cars: [] as any[],
    deathProgress: 0,
    lastHornTime: 0,
    legPhase: 0,
    particles: [] as { x: number, y: number, vx: number, vy: number, life: number }[]
  });

  const getMultiplier = (step: number) => {
    if (step <= 0) return 1.00;
    const list = MULTIPLIERS[difficulty];
    return list[Math.min(step - 1, list.length - 1)];
  };

  const currentMultiplier = useMemo(() => getMultiplier(currentStep), [currentStep, difficulty]);
  const nextMultiplier = useMemo(() => getMultiplier(currentStep + 1), [currentStep, difficulty]);

  const startNewGame = useCallback(() => {
    if (!isPractice && balance < bet) return;
    if (!isPractice) setBalance(prev => prev - bet);
    
    setGameState('PLAYING');
    setShowGameOver(false);
    setCurrentStep(0);
    stateRef.current.chickenX = 125;
    stateRef.current.targetX = 125;
    stateRef.current.cameraScroll = 0;
    stateRef.current.particles = [];
  }, [balance, bet, isPractice]);

  const handleCross = useCallback(() => {
    if (gameState !== 'PLAYING') {
      startNewGame();
      return;
    }

    if (currentStep >= 9) return;

    // Simulation logic for crashing
    const crashProbability = {
      Low: 0.05,
      Medium: 0.12,
      High: 0.22,
      Extreme: 0.35
    }[difficulty];

    const didCrash = Math.random() < crashProbability;

    if (didCrash) {
      setGameState('CRASHED');
      stateRef.current.deathProgress = 0;
      
      // Create feather particles
      const laneX = 250 + currentStep * 150 + 75;
      for(let i = 0; i < 15; i++) {
        stateRef.current.particles.push({
          x: laneX + (Math.random() - 0.5) * 50,
          y: HEIGHT/2 + (Math.random() - 0.5) * 50,
          vx: (Math.random() - 0.5) * 10,
          vy: (Math.random() - 0.5) * 10 - 5,
          life: 1.0
        });
      }

      setTimeout(() => setShowGameOver(true), 1200);
    } else {
      const nextStep = currentStep + 1;
      setCurrentStep(nextStep);
      stateRef.current.targetX = 125 + nextStep * 150; // Move chicken forward
      
      if (nextStep === 9) {
        setGameState('WIN');
        if (!isPractice) setBalance(prev => prev + bet * currentMultiplier);
      }
    }
  }, [gameState, currentStep, difficulty, startNewGame, isPractice, bet, currentMultiplier]);

  const handleCashout = useCallback(() => {
    if (gameState !== 'PLAYING' || currentStep === 0) return;
    
    if (!isPractice) {
      setBalance(prev => prev + bet * currentMultiplier);
    }
    setGameState('IDLE');
    setCurrentStep(0);
  }, [gameState, currentStep, isPractice, bet, currentMultiplier]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    let animationFrameId: number;

    const draw = () => {
      const state = stateRef.current;
      
      // Update target camera scroll to follow chicken
      const targetScroll = Math.max(0, state.chickenX - 300);
      state.cameraScroll += (targetScroll - state.cameraScroll) * 0.1;
      
      // Update chicken position
      state.chickenX += (state.targetX - state.chickenX) * 0.15;

      ctx.save();
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.translate(-state.cameraScroll, 0);

      // 1. Draw Background (Sidewalk + Road)
      // Sidewalk
      ctx.fillStyle = COLORS.GRASS[0];
      ctx.fillRect(-WIDTH, 0, WIDTH + 250, canvas.height);
      
      // Tiles/Details on sidewalk
      ctx.fillStyle = COLORS.GRASS[1];
      for(let i = -10; i < 4; i++) {
        for(let j = 0; j < 10; j++) {
           ctx.fillRect(i * 60 + 10, j * 70 + 10, 40, 50);
        }
      }

      // Trees on sidewalk
      const treePositions = [[-20, 50], [50, 150], [-10, 280], [60, 400], [0, 520]];
      treePositions.forEach(([tx, ty]) => {
         ctx.fillStyle = '#2D3328';
         ctx.beginPath(); ctx.arc(tx + 60, ty, 30, 0, Math.PI * 2); ctx.fill();
         ctx.fillStyle = '#454C3F';
         ctx.beginPath(); ctx.arc(tx + 60, ty - 5, 20, 0, Math.PI * 2); ctx.fill();
      });

      // Road Area
      ctx.fillStyle = COLORS.ROAD;
      ctx.fillRect(250, 0, WIDTH * 10, canvas.height);

      // Road Lines
      ctx.setLineDash([30, 30]);
      ctx.strokeStyle = 'rgba(255,255,255,0.2)';
      ctx.lineWidth = 4;
      for (let i = 1; i < 20; i++) {
        ctx.beginPath();
        ctx.moveTo(250 + i * 150 - 75, 0);
        ctx.lineTo(250 + i * 150 - 75, canvas.height);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // Lane Borders
      ctx.strokeStyle = 'rgba(255,255,255,0.4)';
      ctx.lineWidth = 8;
      ctx.beginPath();
      ctx.moveTo(250, 0);
      ctx.lineTo(250, canvas.height);
      ctx.stroke();

      // Multiplier Indicators UI on the road
      for(let i = 1; i <= 9; i++) {
        // Lane center: Sidewalk end (250) + (i-1)*150 + offset (75) = 250 + 75 + (i-1)*150 = 325 + (i-1)*150
        const laneX = 250 + (i-1) * 150 + 75;
        
        ctx.save();
        ctx.translate(laneX, canvas.height/2);
        
        // Target Circle
        ctx.strokeStyle = i <= currentStep ? COLORS.ACCENT : 'rgba(255,255,255,0.1)';
        ctx.lineWidth = 2;
        ctx.beginPath(); ctx.arc(0, 0, 60, 0, Math.PI * 2); ctx.stroke();
        ctx.beginPath(); ctx.arc(0, 0, 50, 0, Math.PI * 2); ctx.stroke();
        
        // Crosshair lines
        ctx.beginPath(); ctx.moveTo(-60, 0); ctx.lineTo(60, 0); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(0, -60); ctx.lineTo(0, 60); ctx.stroke();

        // Multiplier Text
        ctx.fillStyle = i <= currentStep ? COLORS.ACCENT : 'rgba(255,255,255,0.4)';
        ctx.font = 'bold 24px Inter';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(`${getMultiplier(i).toFixed(2)}x`, 0, 0);
        
        ctx.restore();
      }

      // Draw Particles (Feathers)
      state.particles.forEach((p, idx) => {
        p.x += p.vx;
        p.y += p.vy;
        p.vy += 0.2; // gravity
        p.life -= 0.01;
        
        ctx.fillStyle = `rgba(255, 255, 255, ${p.life})`;
        ctx.beginPath();
        ctx.ellipse(p.x, p.y, 4, 1, Math.atan2(p.vy, p.vx), 0, Math.PI * 2);
        ctx.fill();
      });
      state.particles = state.particles.filter(p => p.life > 0);

      // 2. Draw Chicken
      let jumpY = Math.abs(Math.sin((state.chickenX - 125) * 0.02) * 20);
      let chickenRotation = 0;
      let chickenScaleX = 1;
      let chickenScaleY = 1;
      let chickenAlpha = 1;

      // Animation params based on movement
      const isMoving = Math.abs(state.targetX - state.chickenX) > 0.5;
      if (isMoving) {
        state.legPhase += 0.2;
      }

      if (gameState === 'CRASHED') {
        state.deathProgress += 0.03;
        if (state.deathProgress > 1) state.deathProgress = 1;
        
        // "Run over" animation: Flat on the ground
        jumpY = 0;
        chickenScaleY = Math.max(0.1, 1 - state.deathProgress * 2.5); // More squashed
        chickenScaleX = 1 + state.deathProgress * 0.8; // Wider
        chickenRotation = state.deathProgress * 0.4; // More tilt
      }
      
      // Shadow
      ctx.globalAlpha = chickenAlpha;
      ctx.fillStyle = 'rgba(0,0,0,0.3)';
      ctx.beginPath();
      ctx.ellipse(state.chickenX, canvas.height/2 + 60, 30 * chickenScaleX, 15 * chickenScaleY, 0, 0, Math.PI * 2);
      ctx.fill();

      ctx.save();
      ctx.translate(state.chickenX, canvas.height/2 - jumpY);
      ctx.scale(chickenScaleX, chickenScaleY);
      ctx.rotate(chickenRotation);
      ctx.translate(-state.chickenX, -(canvas.height/2 - jumpY));

      // Draw Blood Splatter if dead
      if (gameState === 'CRASHED' && state.deathProgress > 0.15) {
        ctx.fillStyle = `rgba(160, 0, 0, ${Math.min(0.8, state.deathProgress * 1.2)})`;
        for(let i = 0; i < 8; i++) {
          ctx.beginPath();
          ctx.arc(state.chickenX + (Math.sin(i) * 40 * state.deathProgress), canvas.height/2 + 40 + (Math.cos(i) * 10 * state.deathProgress), (i % 3 + 1) * 6 * state.deathProgress, 0, Math.PI * 2);
          ctx.fill();
        }
      }

      // Body (Cartoon Style closer to screenshot)
      ctx.fillStyle = gameState === 'CRASHED' ? '#D1D1D1' : 'white';
      ctx.beginPath();
      ctx.ellipse(state.chickenX, canvas.height/2 - jumpY, 45, 40, 0, 0, Math.PI * 2);
      ctx.fill();

      // Feathers (Crooked if dead)
      if (gameState === 'CRASHED') {
        ctx.strokeStyle = '#888';
        ctx.lineWidth = 1.5;
        for(let i = 0; i < 6; i++) {
          ctx.beginPath();
          ctx.moveTo(state.chickenX - 30 + (i * 10 - 25), canvas.height/2 - 10 + (i % 3) * 12);
          ctx.lineTo(state.chickenX - 50 - Math.random() * 30, canvas.height/2 - 40 + i * 15);
          ctx.stroke();
        }
      }

      // Head
      ctx.beginPath();
      ctx.arc(state.chickenX + 35, canvas.height/2 - 25 - jumpY, 25, 0, Math.PI * 2);
      ctx.fill();

      // Comb (Red part)
      ctx.fillStyle = gameState === 'CRASHED' ? '#8B0000' : '#FF4D4D';
      ctx.beginPath();
      ctx.arc(state.chickenX + 35, canvas.height/2 - 55 - jumpY, 10, 0, Math.PI * 2);
      ctx.arc(state.chickenX + 45, canvas.height/2 - 50 - jumpY, 8, 0, Math.PI * 2);
      ctx.fill();

      // Eye
      if (gameState === 'CRASHED') {
        // "X" eyes for dead chicken
        ctx.strokeStyle = 'black';
        ctx.lineWidth = 3;
        const xOffset = state.chickenX + 48;
        const yOffset = canvas.height/2 - 30 - jumpY;
        ctx.beginPath(); ctx.moveTo(xOffset - 5, yOffset - 5); ctx.lineTo(xOffset + 5, yOffset + 5); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(xOffset + 5, yOffset - 5); ctx.lineTo(xOffset - 5, yOffset + 5); ctx.stroke();
      } else {
        ctx.fillStyle = 'black';
        ctx.beginPath();
        ctx.arc(state.chickenX + 48, canvas.height/2 - 30 - jumpY, 5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = 'white';
        ctx.beginPath();
        ctx.arc(state.chickenX + 50, canvas.height/2 - 32 - jumpY, 2, 0, Math.PI * 2);
        ctx.fill();
      }

      // Beak
      ctx.fillStyle = '#FF9900';
      ctx.beginPath();
      ctx.moveTo(state.chickenX + 58, canvas.height/2 - 25 - jumpY);
      ctx.lineTo(state.chickenX + 75, canvas.height/2 - 20 - jumpY);
      ctx.lineTo(state.chickenX + 58, canvas.height/2 - 15 - jumpY);
      ctx.closePath();
      ctx.fill();

      // Wing (Animated or crooked)
      ctx.strokeStyle = 'rgba(0,0,0,0.1)';
      ctx.lineWidth = 2;
      ctx.fillStyle = gameState === 'CRASHED' ? '#D3D3D3' : '#F8F8F8';
      
      const wingWiggle = isMoving ? Math.sin(state.legPhase) * 5 : 0;
      ctx.save();
      ctx.translate(state.chickenX - 10, canvas.height/2 + 5 - jumpY);
      if (gameState === 'CRASHED') ctx.rotate(0.5);
      else ctx.rotate(0.2);
      ctx.beginPath();
      ctx.ellipse(0, wingWiggle, 30, 20, 0, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.restore();

      // Legs (Animated while moving)
      ctx.strokeStyle = '#FF9900';
      ctx.lineWidth = 6;
      ctx.lineCap = 'round';
      
      const leg1Y = isMoving ? Math.abs(Math.sin(state.legPhase)) * 10 : 0;
      const leg2Y = isMoving ? Math.abs(Math.cos(state.legPhase)) * 10 : 0;

      ctx.beginPath(); 
      ctx.moveTo(state.chickenX - 10, canvas.height/2 + 35 - jumpY); 
      ctx.lineTo(state.chickenX - 10, canvas.height/2 + 65 - jumpY - (gameState === 'CRASHED' ? 30 : leg1Y)); 
      ctx.stroke();
      
      ctx.beginPath(); 
      ctx.moveTo(state.chickenX + 15, canvas.height/2 + 35 - jumpY); 
      ctx.lineTo(state.chickenX + 15, canvas.height/2 + 65 - jumpY - (gameState === 'CRASHED' ? 30 : leg2Y)); 
      ctx.stroke();
      
      // Feet
      ctx.beginPath(); ctx.moveTo(state.chickenX - 25, canvas.height/2 + 65 - jumpY); ctx.lineTo(state.chickenX + 5, canvas.height/2 + 65 - jumpY); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(state.chickenX, canvas.height/2 + 65 - jumpY); ctx.lineTo(state.chickenX + 30, canvas.height/2 + 65 - jumpY); ctx.stroke();

      ctx.restore();
      ctx.globalAlpha = 1;

      // 3. Draw Cars (Simulation of danger)
      if (gameState === 'PLAYING') {
         // Subtle car passing by in next lane to visually suggest danger
         const nextLaneIdx = currentStep + 1;
         const nextLaneX = 250 + (nextLaneIdx - 1) * 150 + 75;
         
         // SLOWER SPEED: Change from 0.005 to 0.002
         const time = performance.now() * 0.002;
         const carY = (time % 1) * (canvas.height + 200) - 100;

         // Random horn
         if (carY > canvas.height/2 - 20 && carY < canvas.height/2 + 20) {
           if (performance.now() - state.lastHornTime > 3000 && Math.random() < 0.3) {
             state.lastHornTime = performance.now();
           }
         }
         
         // Pick a car style based on lane (different kinds of cars)
         const carStyle = CAR_STYLES[nextLaneIdx % CAR_STYLES.length];
         
         ctx.fillStyle = carStyle.color;
         ctx.beginPath();
         ctx.roundRect(nextLaneX - carStyle.width/2, carY, carStyle.width, carStyle.height, 15);
         ctx.fill();
         // Windows
         ctx.fillStyle = '#A9CCE3';
         ctx.fillRect(nextLaneX - carStyle.width*0.375, carY + 20, carStyle.width*0.75, 30);
         ctx.fillRect(nextLaneX - carStyle.width*0.375, carY + carStyle.height - 50, carStyle.width*0.75, 20);

         // Add some detail like headlights
         ctx.fillStyle = 'white';
         ctx.fillRect(nextLaneX - carStyle.width/2 + 10, carY + carStyle.height - 10, 10, 5);
         ctx.fillRect(nextLaneX + carStyle.width/2 - 20, carY + carStyle.height - 10, 10, 5);
      }

      if (gameState === 'CRASHED') {
         // Draw the car that hit
         const laneX = 250 + currentStep * 150 + 75;
         const carStyle = CAR_STYLES[(currentStep + 1) % CAR_STYLES.length];
         
         // Animate the car hitting
         const impactOffset = Math.sin(state.deathProgress * Math.PI) * 10;
         
         ctx.fillStyle = carStyle.color;
         ctx.beginPath();
         ctx.roundRect(laneX - carStyle.width/2, canvas.height/2 - carStyle.height/2 + impactOffset, carStyle.width, carStyle.height, 15);
         ctx.fill();

         // More blood / feathers on the actual car too
         if (state.deathProgress > 0.4) {
            ctx.fillStyle = 'rgba(120, 0, 0, 0.4)';
            ctx.beginPath();
            ctx.arc(laneX, canvas.height/2 + carStyle.height/2 - 10, 20, 0, Math.PI * 2);
            ctx.fill();
         }

         // Screen shake / Red overlay
         if (state.deathProgress < 0.3) {
            ctx.fillStyle = `rgba(255, 0, 0, ${0.3 - state.deathProgress})`;
            ctx.fillRect(state.cameraScroll, 0, canvas.width, canvas.height);
         }
      }

      ctx.restore();
      animationFrameId = requestAnimationFrame(draw);
    };

    animationFrameId = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(animationFrameId);
  }, [currentStep, gameState, difficulty]);

  return (
    <div className="flex flex-col gap-6 w-full max-w-6xl mx-auto font-sans text-white p-6 md:p-10 min-h-screen bg-[#0D1017]">
      
      {/* Top Navbar */}
      <header className="flex items-center justify-between bg-[#151921] p-4 rounded-2xl border border-white/5 shadow-lg">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 bg-[#FFB800] rounded-xl flex items-center justify-center text-[#151921]">
            <Tractor size={24} weight="fill" />
          </div>
          <h1 className="text-2xl font-black tracking-tight uppercase">Chicken Road</h1>
        </div>

        <div className="flex items-center gap-6">
          {/* Play/Practice Toggle */}
          <div className="flex bg-[#0D1017] p-1 rounded-full border border-white/5">
            <button 
              onClick={() => setIsPractice(false)}
              className={`px-6 py-2 rounded-full text-sm font-bold transition-all ${!isPractice ? 'bg-[#FFB800] text-[#0D1017] shadow-lg' : 'text-white/40 hover:text-white/60'}`}
            >
              PLAY
            </button>
            <button 
              onClick={() => setIsPractice(true)}
              className={`px-6 py-2 rounded-full text-sm font-bold transition-all ${isPractice ? 'bg-[#FFB800] text-[#0D1017] shadow-lg' : 'text-white/40 hover:text-white/60'}`}
            >
              PRACTICE
            </button>
          </div>

          <div className="flex items-center gap-4">
             <div className="flex flex-col items-end">
               <span className="text-[10px] text-white/40 font-bold uppercase tracking-widest">Balance</span>
               <span className="text-lg font-black text-[#FFB800]">ETB {balance.toLocaleString(undefined, { minimumFractionDigits: 2 })}</span>
             </div>
             <div className="h-8 w-px bg-white/10 mx-2" />
             <div className="flex gap-2">
               <button className="p-2 hover:bg-white/5 rounded-lg text-white/60 transition-colors">
                 <Maximize2 size={20} />
               </button>
             </div>
          </div>
        </div>
      </header>

      {/* Main Game Area */}
      <main className="grid grid-cols-1 lg:grid-cols-[1fr_320px] gap-6 flex-1">
        
        {/* Canvas & Controls Container */}
        <section className="flex flex-col gap-6">
          <div className="relative aspect-[16/9] bg-[#151921] rounded-[2.5rem] overflow-hidden border border-white/5 shadow-2xl group">
             <canvas 
               ref={canvasRef}
               width={1200}
               height={675}
               className="w-full h-full object-cover"
             />

             {/* Status Overlay */}
             <AnimatePresence>
               {showGameOver && (
                 <motion.div 
                   initial={{ opacity: 0 }}
                   animate={{ opacity: 1 }}
                   className="absolute inset-0 bg-red-950/40 backdrop-blur-sm flex flex-col items-center justify-center z-30"
                 >
                   <div className="bg-black/60 p-10 rounded-[3rem] border border-red-500/30 flex flex-col items-center gap-4 text-center">
                      <div className="w-20 h-20 bg-red-500/20 text-red-500 rounded-full flex items-center justify-center mb-2">
                        <Zap size={40} />
                      </div>
                      <h2 className="text-4xl font-black italic uppercase tracking-tighter text-red-500">WASTED</h2>
                      <p className="text-white/60 font-medium">You got hit by a car in lane {currentStep + 1}!</p>
                      <button 
                        onClick={startNewGame}
                        className="mt-4 bg-white text-black px-10 py-4 rounded-2xl font-black text-lg hover:scale-105 active:scale-95 transition-transform"
                      >
                        RETRY
                      </button>
                   </div>
                 </motion.div>
               )}

               {gameState === 'WIN' && (
                 <motion.div 
                   initial={{ opacity: 0 }}
                   animate={{ opacity: 1 }}
                   className="absolute inset-0 bg-[#FFB800]/20 backdrop-blur-sm flex flex-col items-center justify-center z-30"
                 >
                   <div className="bg-black/80 p-12 rounded-[3.5rem] border border-[#FFB800]/50 flex flex-col items-center gap-4 text-center shadow-[0_0_50px_rgba(255,184,0,0.2)]">
                      <div className="w-24 h-24 bg-[#FFB800] text-black rounded-full flex items-center justify-center mb-2 shadow-lg shadow-[#FFB800]/30 animate-bounce">
                        <Trophy size={48} />
                      </div>
                      <h2 className="text-5xl font-black italic uppercase tracking-tighter text-[#FFB800]">JACKPOT!</h2>
                      <div className="flex flex-col">
                        <span className="text-white/40 uppercase font-black text-xs tracking-widest">Total Win</span>
                        <span className="text-4xl font-black text-white">ETB {(bet * currentMultiplier).toLocaleString()}</span>
                      </div>
                      <button 
                        onClick={startNewGame}
                        className="mt-6 bg-[#FFB800] text-black px-12 py-5 rounded-2xl font-black text-xl hover:scale-105 active:scale-95 transition-transform"
                      >
                        COLLECT
                      </button>
                   </div>
                 </motion.div>
               )}
             </AnimatePresence>

             {/* Live Score/Step indicator */}
             <div className="absolute top-8 left-8 flex gap-3">
                <div className="bg-black/60 backdrop-blur-md px-5 py-3 rounded-2xl border border-white/10 flex flex-col">
                   <span className="text-[10px] text-white/40 font-bold uppercase tracking-widest">Current Multiplier</span>
                   <span className="text-2xl font-black text-[#FFB800]">{currentMultiplier.toFixed(2)}x</span>
                </div>
                <div className="bg-black/60 backdrop-blur-md px-5 py-3 rounded-2xl border border-white/10 flex flex-col">
                   <span className="text-[10px] text-white/40 font-bold uppercase tracking-widest">Lanes Crossed</span>
                   <span className="text-2xl font-black text-white">{currentStep}/9</span>
                </div>
             </div>
          </div>

          <div className="flex flex-col gap-4">
             <div className="grid grid-cols-1 md:grid-cols-[1fr_auto] gap-4 items-end">
                <div className="flex flex-col gap-2">
                   <label className="text-xs font-black text-white/40 uppercase tracking-widest px-2">Difficulty</label>
                   <div className="relative">
                      <select 
                        value={difficulty}
                        onChange={(e) => setDifficulty(e.target.value as Difficulty)}
                        className="w-full bg-[#151921] border border-white/5 p-4 rounded-2xl text-lg font-bold appearance-none cursor-pointer hover:border-white/20 transition-colors focus:ring-2 focus:ring-[#FFB800]/50 outline-none"
                      >
                        <option>Low</option>
                        <option>Medium</option>
                        <option>High</option>
                        <option>Extreme</option>
                      </select>
                      <ChevronDown className="absolute right-5 top-1/2 -translate-y-1/2 text-white/40 pointer-events-none" />
                   </div>
                </div>

                <div className="flex gap-4">
                   {gameState === 'PLAYING' && currentStep > 0 && (
                     <button
                        onClick={handleCashout}
                        className="bg-white/10 hover:bg-white/20 text-white font-black py-6 px-10 rounded-2xl transition-all border border-white/10 text-xl"
                     >
                       CASHOUT
                     </button>
                   )}
                   <button 
                     onClick={handleCross}
                     disabled={gameState === 'WIN' || gameState === 'CRASHED'}
                     className={`relative overflow-hidden ${gameState === 'PLAYING' ? 'bg-[#FFB800] shadow-[0_0_30px_rgba(255,184,0,0.3)] hover:bg-[#FFD443]' : 'bg-white text-black hover:bg-gray-100'} font-black py-6 px-16 rounded-2xl transition-all transform active:scale-95 text-2xl uppercase group`}
                   >
                     <div className="absolute inset-0 bg-white/20 -translate-x-full group-hover:translate-x-0 transition-transform duration-500 ease-out skew-x-12" />
                     <span className="relative">
                        {gameState === 'PLAYING' ? `CROSS! (${getMultiplier(currentStep + 1).toFixed(2)}x)` : 'New Game'}
                     </span>
                   </button>
                </div>
             </div>
          </div>
        </section>

        {/* Sidebar panels */}
        <aside className="flex flex-col gap-6">
          {/* Game Active Card */}
          <div className="bg-gradient-to-br from-[#151921] to-[#1a1f29] p-8 rounded-[2rem] border border-white/5 flex flex-col gap-6 shadow-xl relative overflow-hidden group">
            <div className="absolute top-0 right-0 p-4 opacity-5 group-hover:opacity-10 transition-opacity">
               <Zap size={80} />
            </div>
            <div className="flex items-center gap-3 text-[#FFB800]">
              <div className="w-2 h-2 rounded-full bg-[#FFB800] animate-pulse" />
              <h3 className="text-sm font-black uppercase tracking-widest">Game Active</h3>
            </div>
            <div className="flex flex-col gap-4">
              <div className="flex justify-between items-center border-b border-white/5 pb-4">
                <span className="text-white/40 text-sm font-medium">Bet Amount</span>
                <span className="text-lg font-bold text-white">ETB {bet.toFixed(2)}</span>
              </div>
              <div className="flex justify-between items-center border-b border-white/5 pb-4">
                <span className="text-white/40 text-sm font-medium">Roads Crossed</span>
                <span className="text-lg font-bold text-white">{currentStep}</span>
              </div>
              <div className="flex justify-between items-center">
                <span className="text-white/40 text-sm font-medium">Pending Win</span>
                <span className="text-xl font-black text-[#FFB800]">ETB {(bet * currentMultiplier).toFixed(2)}</span>
              </div>
            </div>
          </div>

          {/* How to Play Card */}
          <div className="bg-[#151921]/50 p-8 rounded-[2rem] border border-white/5 flex flex-col gap-6">
            <div className="flex items-center gap-3 text-white/60">
              <CircleHelp size={20} />
              <h3 className="text-sm font-black uppercase tracking-widest">How to Play</h3>
            </div>
            <div className="flex flex-col gap-4">
              <ol className="flex flex-col gap-4 text-xs font-medium text-white/40 list-decimal pl-4">
                <li>Choose difficulty level to adjust risk & reward.</li>
                <li>Set your bet amount (Practice mode uses demo money).</li>
                <li>Click <span className="text-[#FFB800] font-black">CROSS</span> to move to the next lane.</li>
                <li>Avoid being hit by vehicles! Each success grows your multiplier.</li>
                <li>Cash out at any point or reach lane 9 to win the full jackpot!</li>
              </ol>
            </div>
          </div>

          {/* Info Banner */}
          <div className="bg-[#FFB800]/5 p-6 rounded-2xl border border-[#FFB800]/10 flex items-start gap-4">
             <Info className="text-[#FFB800] flex-shrink-0" size={20} />
             <p className="text-[10px] leading-relaxed text-white/40 font-medium">
               This is a simulation. Probability is based on chosen difficulty. Maximum multiplier varies per lane. Always play responsibly.
             </p>
          </div>
        </aside>

      </main>

      {/* Footer */}
      <footer className="mt-auto pt-10 pb-6 flex items-center justify-between text-white/20 text-[10px] font-black uppercase tracking-[0.4em]">
        <span>&copy; 2026 Chicken Road Inc.</span>
        <div className="flex gap-10">
          <a href="#" className="hover:text-white transition-colors">Terms of Service</a>
          <a href="#" className="hover:text-white transition-colors">Privacy Policy</a>
          <a href="#" className="hover:text-white transition-colors">Fairness Policy</a>
        </div>
      </footer>

    </div>
  );
};

export default Game;
