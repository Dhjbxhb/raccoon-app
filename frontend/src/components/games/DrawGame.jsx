import React, { useState, useEffect, useCallback, useRef, memo } from 'react';
import { Pen, Eraser, Undo, Trash2, SkipForward, ArrowRight, X, Send } from 'lucide-react';
import '@/styles/draw-game.css';

/**
 * DrawGame - Premium Real-Time Multiplayer Draw & Guess Game
 * Exact match to provided design reference
 * 
 * Features:
 * - Real-time drawing sync via WebSocket
 * - Adaptive camera layouts (2/3/4 players)
 * - 30 second rounds with timer
 * - Voice and text guessing
 * - Smooth, lag-free drawing
 */

// Color palette
const COLORS = [
  '#000000', // Black
  '#ef4444', // Red
  '#f59e0b', // Orange/Yellow
  '#22c55e', // Green
  '#3b82f6', // Blue
  '#06b6d4', // Teal
  '#8b5cf6', // Purple
  '#ffffff', // White
];

// Brush sizes
const BRUSH_SIZES = [4, 8, 12, 16, 20];
// One extra point lets the server reject an oversized gesture as a whole.
const MAX_STROKE_PREVIEW_POINTS = 4097;

function fillCanvas(ctx, canvas) {
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
}

function drawStroke(ctx, stroke) {
  if (!stroke.points || stroke.points.length < 2) return;

  ctx.beginPath();
  ctx.strokeStyle = stroke.tool === 'eraser' ? '#ffffff' : stroke.color;
  ctx.lineWidth = stroke.width;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.moveTo(stroke.points[0][0], stroke.points[0][1]);
  for (let i = 1; i < stroke.points.length; i++) {
    ctx.lineTo(stroke.points[i][0], stroke.points[i][1]);
  }
  ctx.stroke();
}

// === DRAWING CANVAS COMPONENT ===
const DrawingCanvas = memo(({ 
  isDrawer, 
  strokes, 
  onStroke, 
  onUndo, 
  onClear,
  currentColor,
  brushSize,
  tool
}) => {
  const canvasRef = useRef(null);
  const committedStrokes = useRef(strokes);
  const draft = useRef(null);
  const raster = useRef(null);
  const pendingFrame = useRef(null);

  const releaseRaster = useCallback(() => {
    if (raster.current) {
      raster.current.canvas.width = 0;
      raster.current.canvas.height = 0;
      raster.current = null;
    }
  }, []);

  const schedulePaint = useCallback(() => {
    if (pendingFrame.current !== null) return;
    pendingFrame.current = requestAnimationFrame(() => {
      pendingFrame.current = null;
      const canvas = canvasRef.current;
      if (!canvas) return;
      const ctx = canvas.getContext('2d', { alpha: false });
      const history = committedStrokes.current;

      if (!history.length) {
        releaseRaster();
        fillCanvas(ctx, canvas);
      } else {
        if (!raster.current) {
          const backing = document.createElement('canvas');
          backing.width = canvas.width;
          backing.height = canvas.height;
          raster.current = { canvas: backing, strokes: null };
        }
        const backing = raster.current;
        if (backing.strokes !== history) {
          const backingContext = backing.canvas.getContext('2d', { alpha: false });
          fillCanvas(backingContext, backing.canvas);
          history.forEach(stroke => drawStroke(backingContext, stroke));
          backing.strokes = history;
        }
        ctx.drawImage(backing.canvas, 0, 0);
      }
      if (draft.current) drawStroke(ctx, draft.current);
    });
  }, [releaseRaster]);

  useEffect(() => {
    committedStrokes.current = strokes;
    schedulePaint();
  }, [strokes, schedulePaint]);

  useEffect(() => {
    if (!isDrawer && draft.current) {
      draft.current = null;
      schedulePaint();
    }
  }, [isDrawer, schedulePaint]);

  useEffect(() => () => {
    if (pendingFrame.current !== null) {
      cancelAnimationFrame(pendingFrame.current);
      pendingFrame.current = null;
    }
    draft.current = null;
    releaseRaster();
  }, [releaseRaster]);

  const getCanvasPoint = (event) => {
    const canvas = canvasRef.current;
    const rect = canvas.getBoundingClientRect();
    const point = event.touches ? event.touches[0] : event;
    return [
      (point.clientX - rect.left) * (canvas.width / rect.width),
      (point.clientY - rect.top) * (canvas.height / rect.height)
    ];
  };

  const startDrawing = (event) => {
    if (!isDrawer) return;
    event.preventDefault();
    draft.current = {
      points: [getCanvasPoint(event)],
      color: currentColor,
      width: brushSize,
      tool,
    };
    schedulePaint();
  };

  const draw = (event) => {
    const stroke = draft.current;
    if (!isDrawer || !stroke) return;
    event.preventDefault();
    if (stroke.points.length >= MAX_STROKE_PREVIEW_POINTS) return;

    const point = getCanvasPoint(event);
    const last = stroke.points[stroke.points.length - 1];
    const dx = point[0] - last[0];
    const dy = point[1] - last[1];
    if (dx * dx + dy * dy > 4) {
      stroke.points.push(point);
      schedulePaint();
    }
  };

  const endDrawing = () => {
    const stroke = draft.current;
    if (!stroke) return;
    draft.current = null;
    if (isDrawer && stroke.points.length >= 2) onStroke(stroke);
    schedulePaint();
  };

  return (
    <div className="relative w-full h-full">
      <canvas
        ref={canvasRef}
        width={800}
        height={600}
        className="w-full h-full bg-white rounded-lg"
        style={{ 
          touchAction: isDrawer ? 'none' : 'pan-y',
          cursor: isDrawer ? (tool === 'eraser' ? 'cell' : 'crosshair') : 'default'
        }}
        onMouseDown={startDrawing}
        onMouseMove={draw}
        onMouseUp={endDrawing}
        onMouseLeave={endDrawing}
        onTouchStart={startDrawing}
        onTouchMove={draw}
        onTouchEnd={endDrawing}
        onTouchCancel={endDrawing}
      />
    </div>
  );
});

// === TOOLS PANEL ===
const ToolsPanel = memo(({ 
  isDrawer,
  isMobile = false,
  currentColor, 
  setCurrentColor, 
  brushSize, 
  setBrushSize,
  tool,
  setTool,
  onUndo,
  onClear
}) => {
  if (!isDrawer) return null;
  
  return (
    <div
      className={`flex flex-col rounded-2xl border border-purple-500/20 bg-[#141426]/90 shadow-[0_20px_60px_rgba(0,0,0,0.25)] ${
        isMobile ? 'gap-5 p-4' : 'gap-4 p-4'
      }`}
      data-testid={isMobile ? 'draw-mobile-tools-panel' : 'draw-tools-panel'}
    >
      <div className="text-sm font-semibold tracking-[0.2em] text-white/70 uppercase">Tools</div>
      
      {/* Tool buttons */}
      <div className="grid grid-cols-2 gap-3">
        <button
          onClick={() => setTool('pen')}
          className={`flex items-center justify-center gap-2 rounded-xl px-4 transition-all ${
            tool === 'pen' 
              ? 'bg-purple-600 text-white shadow-[0_0_24px_rgba(168,85,247,0.35)]' 
              : 'bg-white/10 text-white/70 hover:bg-white/20'
          } ${isMobile ? 'min-h-[3.5rem] py-4' : 'py-3'}`}
          data-testid="draw-tool-pen"
        >
          <Pen size={20} />
          <span className="text-sm font-medium">Pen</span>
        </button>
        <button
          onClick={() => setTool('eraser')}
          className={`flex items-center justify-center gap-2 rounded-xl px-4 transition-all ${
            tool === 'eraser' 
              ? 'bg-purple-600 text-white shadow-[0_0_24px_rgba(168,85,247,0.35)]' 
              : 'bg-white/10 text-white/70 hover:bg-white/20'
          } ${isMobile ? 'min-h-[3.5rem] py-4' : 'py-3'}`}
          data-testid="draw-tool-eraser"
        >
          <Eraser size={20} />
          <span className="text-sm font-medium">Eraser</span>
        </button>
      </div>
      
      {/* Color palette */}
      <div className={`grid grid-cols-4 ${isMobile ? 'gap-4' : 'gap-3'}`}>
        {COLORS.map(color => (
          <button
            key={color}
            onClick={() => setCurrentColor(color)}
            className={`rounded-2xl border-2 transition-transform hover:scale-105 ${
              currentColor === color ? 'border-purple-300 scale-105 shadow-[0_0_24px_rgba(168,85,247,0.3)]' : 'border-white/15'
            } h-12 w-full min-w-0 sm:h-14`}
            style={{ backgroundColor: color }}
            data-testid={`draw-color-${color}`}
          />
        ))}
      </div>
      
      {/* Brush size */}
      <div className={`flex flex-col rounded-2xl bg-white/5 ${isMobile ? 'gap-3 p-3' : 'gap-2'}`}>
        <div className="flex items-center justify-between text-xs uppercase tracking-[0.2em] text-white/50">
          <span>Brush</span>
          <span>{brushSize}px</span>
        </div>
        <input
          type="range"
          min="4"
          max="20"
          value={brushSize}
          onInput={(e) => setBrushSize(Number(e.target.value))}
          onChange={(e) => setBrushSize(Number(e.target.value))}
          className={`w-full accent-purple-500 cursor-pointer ${isMobile ? 'min-h-[2rem]' : ''}`}
          style={{ accentColor: '#a855f7' }}
          data-testid="draw-brush-size"
        />
        <div className="flex items-center justify-center rounded-2xl bg-white/5 py-3">
          <div 
            className="rounded-full bg-white shadow-[0_0_20px_rgba(255,255,255,0.35)]"
            style={{ width: brushSize, height: brushSize }}
          />
        </div>
      </div>
      
      {/* Undo / Clear */}
      <div className="flex gap-2">
        <button
          onClick={onUndo}
          className={`flex-1 rounded-xl bg-white/10 px-4 text-white/80 hover:bg-white/20 transition-colors ${isMobile ? 'min-h-[3.25rem] py-4' : 'py-3'}`}
          data-testid="draw-undo-btn"
        >
          <Undo size={18} className="mx-auto" />
        </button>
        <button
          onClick={onClear}
          className={`flex-1 rounded-xl bg-white/10 px-4 text-white/80 hover:bg-white/20 transition-colors ${isMobile ? 'min-h-[3.25rem] py-4' : 'py-3'}`}
          data-testid="draw-clear-btn"
        >
          <Trash2 size={18} className="mx-auto" />
        </button>
      </div>
    </div>
  );
});

// === CHAT PANEL ===
const ChatPanel = memo(({ 
  messages, 
  onSendMessage,
  isDrawer,
  hasGuessed
}) => {
  const [inputValue, setInputValue] = useState('');
  const messagesRef = useRef(null);
  
  useEffect(() => {
    const container = messagesRef.current;
    if (container) container.scrollTop = container.scrollHeight;
  }, [messages]);
  
  const handleSubmit = (e) => {
    e.preventDefault();
    if (inputValue.trim() && !isDrawer && !hasGuessed) {
      onSendMessage(inputValue.trim());
      setInputValue('');
    }
  };
  
  return (
    <div className="flex h-full flex-col overflow-hidden rounded-[1.5rem] border border-[#6f38a7] bg-[#140922]/95 shadow-[0_0_20px_rgba(168,85,247,0.12)]">
      <div className="border-b border-[#5a2a87] px-4 py-3">
        <span className="text-base font-semibold text-white/90">Chat</span>
      </div>
      
      {/* Messages */}
      <div ref={messagesRef} className="min-h-0 flex-1 overflow-y-auto break-words px-3 py-3 space-y-2">
        {messages.map((msg, idx) => (
          <div key={idx} className={`${msg.isCorrect ? 'text-center' : ''}`}>
            {msg.isCorrect ? (
              <div className="rounded-2xl bg-[#25103f] px-3 py-2 text-sm font-medium text-yellow-200 shadow-[0_0_16px_rgba(168,85,247,0.12)]">
                {msg.username} guessed it! +{msg.points} pts
              </div>
            ) : (
              <div className="flex items-start gap-2 rounded-2xl bg-[#1d0c31] px-3 py-2">
                <div className="h-8 w-8 rounded-full bg-gradient-to-br from-purple-500 to-pink-500 flex-shrink-0" />
                <div className="min-w-0">
                  <span className="text-sm font-semibold text-white/90">{msg.username}</span>
                  <p className="text-white/80 text-sm leading-snug">{msg.content}</p>
                </div>
              </div>
            )}
          </div>
        ))}
      </div>
      
      {/* Input */}
      {!isDrawer ? (
        <form onSubmit={handleSubmit} className="border-t border-[#5a2a87] p-3">
          <div className="flex gap-2">
            <input
              type="text"
              value={inputValue}
              onChange={(e) => setInputValue(e.target.value)}
              placeholder={hasGuessed ? "Waiting for others..." : "Type your guess..."}
              disabled={hasGuessed}
              className="min-w-0 flex-1 rounded-2xl border border-[#6b38a2] bg-[#12081e] px-3 py-2 text-white text-base placeholder:text-[#8b67b3] focus:outline-none focus:border-[#b070ff] disabled:opacity-50"
              data-testid="draw-guess-input"
            />
            <button
              type="submit"
              disabled={hasGuessed || !inputValue.trim()}
              className="rounded-2xl bg-gradient-to-r from-[#7a35e8] to-[#a44eff] px-4 text-white disabled:opacity-50 disabled:cursor-not-allowed hover:opacity-95 transition-colors"
              data-testid="draw-send-guess-btn"
            >
              <Send size={18} />
            </button>
          </div>
        </form>
      ) : (
        <div className="border-t border-[#5a2a87] px-4 py-3 text-sm text-white/55" data-testid="draw-drawer-status">
          Guess input is hidden while you draw.
        </div>
      )}
    </div>
  );
});

// === PLAYER VIDEO GRID (Feud-identical layout) ===
const PlayerVideoGrid = memo(({ 
  players, 
  localStream, 
  remoteStream,
  currentDrawerId,
  myUserId
}) => {
  // Find me and partner from players array
  const me = players.find(p => p.user_id === myUserId) || players[0];
  const partner = players.find(p => p.user_id !== myUserId) || players[1];
  
  return (
    <div className="draw-game-videos flex items-start justify-center gap-3 sm:gap-4">
      {/* My Card */}
      <div className="flex flex-col items-center">
        <div 
          className={`w-[8.5rem] h-[6.5rem] sm:w-[10rem] sm:h-[7.5rem] lg:w-[12rem] lg:h-[8.5rem] rounded-[1.35rem] overflow-hidden border-2 ${
            me?.user_id === currentDrawerId 
              ? 'border-purple-500 shadow-lg shadow-purple-500/30' 
              : 'border-purple-500/50'
          }`}
          style={{
            background: 'linear-gradient(135deg, rgba(139, 92, 246, 0.35), rgba(168, 85, 247, 0.22))',
            boxShadow: '0 0 24px rgba(168, 85, 247, 0.35)'
          }}
        >
          {localStream ? (
            <video
              autoPlay
              muted
              playsInline
              ref={el => {
                if (el && el.srcObject !== localStream) {
                  el.srcObject = localStream;
                  el.play().catch(() => {});
                }
              }}
              className="h-full w-full object-cover scale-x-[-1]"
            />
          ) : (
            <div className="w-full h-full flex items-center justify-center text-white text-2xl font-bold">
              {me?.username?.charAt(0)?.toUpperCase() || '?'}
            </div>
          )}
        </div>
        <div className="-mt-4 rounded-full bg-[#1f0d33]/95 px-4 py-1.5 text-white text-sm font-semibold shadow-[0_0_12px_rgba(0,0,0,0.25)]">
          {me?.username || 'You'}
        </div>
      </div>
      
      {/* Partner Card */}
      {partner && (
      <div className="flex flex-col items-center">
        <div 
          className={`w-[8.5rem] h-[6.5rem] sm:w-[10rem] sm:h-[7.5rem] lg:w-[12rem] lg:h-[8.5rem] rounded-[1.35rem] overflow-hidden border-2 ${
            partner.user_id === currentDrawerId 
              ? 'border-purple-500 shadow-lg shadow-purple-500/30' 
              : 'border-purple-500/50'
          }`}
          style={{
            background: 'linear-gradient(135deg, rgba(139, 92, 246, 0.35), rgba(168, 85, 247, 0.22))',
            boxShadow: '0 0 24px rgba(168, 85, 247, 0.35)'
          }}
        >
          {remoteStream ? (
            <video
              autoPlay
              playsInline
              ref={el => {
                if (el && el.srcObject !== remoteStream) {
                  el.srcObject = remoteStream;
                  el.play().catch(() => {});
                }
              }}
              className="h-full w-full object-cover"
            />
          ) : (
            <div className="w-full h-full flex items-center justify-center text-white text-2xl font-bold">
              {partner.username?.charAt(0)?.toUpperCase() || '?'}
            </div>
          )}
        </div>
        <div className="-mt-4 rounded-full bg-[#1f0d33]/95 px-4 py-1.5 text-white text-sm font-semibold shadow-[0_0_12px_rgba(0,0,0,0.25)]">
          {partner.username || 'Stranger'}
        </div>
      </div>
      )}
    </div>
  );
});

// === TIMER COMPONENT ===
const Timer = memo(({ seconds, total }) => {
  const progress = (seconds / total) * 100;
  const isLow = seconds <= 10;
  
  return (
    <div className="flex items-center gap-2">
      <div className={`w-12 h-12 rounded-full border-4 flex items-center justify-center ${
        isLow ? 'border-red-500 text-red-400' : 'border-purple-500 text-white'
      }`}>
        <span className="text-lg font-bold">
          {String(Math.floor(seconds / 60)).padStart(2, '0')}:{String(seconds % 60).padStart(2, '0')}
        </span>
      </div>
    </div>
  );
});

// === GUESS PROGRESS ===
const GuessProgress = memo(({ guessedCount, totalGuessers }) => {
  const dots = [];
  for (let i = 0; i < totalGuessers; i++) {
    dots.push(
      <div 
        key={i}
        className={`w-4 h-4 rounded-full transition-colors ${
          i < guessedCount ? 'bg-green-500' : 'bg-white/20'
        }`}
      />
    );
  }
  
  return (
    <div className="flex items-center gap-2">
      <span className="text-white/70 text-sm">Guesses</span>
      <div className="flex gap-1">
        {dots}
      </div>
    </div>
  );
});

// === MAIN DRAW GAME COMPONENT ===
const DrawGame = ({ 
  socket,
  sessionId,
  userId,
  username,
  partnerUsername,
  localStream,
  remoteStream,
  onClose,
  initialGameState
}) => {
  // Game state
  const [gameState, setGameState] = useState(initialGameState || null);
  const [strokes, setStrokes] = useState(() => initialGameState?.canvas_data || []);
  const [messages, setMessages] = useState([]);
  const [timeLeft, setTimeLeft] = useState(30);
  const [showRoundEnd, setShowRoundEnd] = useState(false);
  const [roundEndData, setRoundEndData] = useState(null);
  const [showGameEnd, setShowGameEnd] = useState(false);
  const [drawError, setDrawError] = useState(null);
  
  // Drawing state
  const [currentColor, setCurrentColor] = useState('#000000');
  const [brushSize, setBrushSize] = useState(8);
  const [tool, setTool] = useState('pen');
  
  const timerRef = useRef(null);
  const isDrawer = gameState?.is_drawer || false;
  const hasGuessed = gameState?.has_guessed || false;
  const [isDesktop, setIsDesktop] = useState(() => window.innerWidth >= 1024);

  useEffect(() => {
    const handleResize = () => setIsDesktop(window.innerWidth >= 1024);
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);
  
  // Build players list from game state
  const players = gameState?.players || [
    { user_id: userId, username: username || 'You', is_drawer: isDrawer },
    { user_id: 'partner', username: partnerUsername || 'Partner', is_drawer: !isDrawer }
  ];
  
  // Socket event handlers
  useEffect(() => {
    if (!socket) return;
    
    const handleGameStarted = (data) => {
      setGameState(data.game_state);
      setStrokes(data.game_state?.canvas_data || []);
      setTimeLeft(data.game_state?.round_time_limit || 30);
      setDrawError(null);
    };
    
    const handleStrokeReceived = (data) => {
      setStrokes(prev => [...prev, data.stroke]);
      setDrawError(null);
    };
    
    const handleUndo = (data) => {
      console.log('Undo received:', data);
      if (data.removed_stroke_id) {
        setStrokes(prev => prev.filter(s => s.id !== data.removed_stroke_id));
        setDrawError(null);
      }
    };
    
    const handleCanvasCleared = () => {
      console.log('Canvas cleared');
      setStrokes([]);
      setDrawError(null);
    };

    const handleDrawError = (data) => setDrawError(data.message || 'Drawing could not be saved.');
    
    const handleGuessResult = (data) => {
      console.log('Guess result:', data);
      setMessages(prev => [...prev, {
        username: data.player_username || 'Player',
        content: data.guess,
        isCorrect: data.correct,
        points: data.points_earned
      }]);
      
      if (data.game_state) {
        setGameState(data.game_state);
      }
    };
    
    const handleRoundEnded = (data) => {
      setShowRoundEnd(true);
      setRoundEndData(data);
      
      // Stop timer
      if (timerRef.current) {
        clearInterval(timerRef.current);
      }
    };
    
    const handleRoundStarted = (data) => {
      setGameState(data.game_state);
      setStrokes([]);
      setMessages([]);
      setTimeLeft(data.game_state?.round_time_limit || 30);
      setShowRoundEnd(false);
      setRoundEndData(null);
      setDrawError(null);
    };
    
    const handleGameEnded = (data) => {
      console.log('Game ended:', data);
      setShowGameEnd(true);
      setRoundEndData(data);
      
      if (timerRef.current) {
        clearInterval(timerRef.current);
      }
    };
    
    socket.on('draw_game_started', handleGameStarted);
    socket.on('draw_stroke_received', handleStrokeReceived);
    socket.on('draw_undo', handleUndo);
    socket.on('draw_canvas_cleared', handleCanvasCleared);
    socket.on('draw_error', handleDrawError);
    socket.on('draw_guess_result', handleGuessResult);
    socket.on('draw_round_ended', handleRoundEnded);
    socket.on('draw_round_started', handleRoundStarted);
    socket.on('draw_game_ended', handleGameEnded);
    
    return () => {
      socket.off('draw_game_started', handleGameStarted);
      socket.off('draw_stroke_received', handleStrokeReceived);
      socket.off('draw_undo', handleUndo);
      socket.off('draw_canvas_cleared', handleCanvasCleared);
      socket.off('draw_error', handleDrawError);
      socket.off('draw_guess_result', handleGuessResult);
      socket.off('draw_round_ended', handleRoundEnded);
      socket.off('draw_round_started', handleRoundStarted);
      socket.off('draw_game_ended', handleGameEnded);
    };
  }, [socket]);
  
  // Timer countdown
  useEffect(() => {
    if (showRoundEnd || showGameEnd) return;
    
    timerRef.current = setInterval(() => {
      setTimeLeft(prev => {
        if (prev <= 1) {
          // Time's up - emit event
          socket?.emit('draw_time_up');
          clearInterval(timerRef.current);
          return 0;
        }
        return prev - 1;
      });
    }, 1000);
    
    return () => {
      if (timerRef.current) {
        clearInterval(timerRef.current);
      }
    };
  }, [showRoundEnd, showGameEnd, socket]);
  
  const sendCanvasAction = useCallback((event, payload) => {
    if (!socket?.connected) {
      setDrawError('Reconnect to continue drawing.');
      return;
    }
    if (payload) socket.emit(event, payload);
    else socket.emit(event);
  }, [socket]);

  // Keep completed strokes only after the server broadcasts acceptance.
  const handleStroke = useCallback((stroke) => {
    sendCanvasAction('draw_stroke', { stroke });
  }, [sendCanvasAction]);
  
  // Handle undo
  const handleUndo = useCallback(() => {
    sendCanvasAction('draw_undo');
  }, [sendCanvasAction]);
  
  // Handle clear
  const handleClear = useCallback(() => {
    sendCanvasAction('draw_clear');
  }, [sendCanvasAction]);
  
  // Handle guess submission
  const handleSendMessage = useCallback((guess) => {
    socket?.emit('draw_guess', { guess });
    // Optimistically add to messages
    setMessages(prev => [...prev, {
      username: username || 'You',
      content: guess,
      isCorrect: false
    }]);
  }, [socket, username]);
  
  // Handle skip turn
  const handleSkipTurn = useCallback(() => {
    socket?.emit('draw_skip_turn');
  }, [socket]);
  
  // Handle next round
  const handleNextRound = useCallback(() => {
    socket?.emit('draw_next_round');
  }, [socket]);
  
  // Handle leave game
  const handleLeaveGame = useCallback(() => {
    socket?.emit('end_draw_game');
    onClose?.();
  }, [socket, onClose]);
  
  // Handle play again
  const handlePlayAgain = useCallback(() => {
    setShowGameEnd(false);
    setShowRoundEnd(false);
    setStrokes([]);
    setMessages([]);
    socket?.emit('start_draw_game');
  }, [socket]);
  
  return (
    <div 
      className="draw-game-screen fixed inset-0 z-50 flex flex-col"
      style={{ background: 'transparent' }}
      data-testid="draw-game-container"
    >
      {/* Header — compact on mobile */}
      <div className="relative z-10 flex items-center justify-between px-3 py-2 sm:p-4 border-b border-purple-500/20">
        <button
          onClick={handleLeaveGame}
          className="flex items-center gap-1.5 px-3 py-1.5 bg-white/10 hover:bg-white/20 rounded-lg text-white text-sm transition-colors"
          data-testid="draw-leave-btn"
        >
          <X size={16} />
          <span className="hidden sm:inline">Leave</span>
        </button>
        
        <div className="flex flex-col items-center">
          <h1 className="text-base sm:text-2xl font-bold text-white tracking-wide">
            DRAW & GUESS
          </h1>
          <span className="text-xs sm:text-sm text-purple-400">
            Round {gameState?.current_round || 1}/{gameState?.total_rounds || 2}
          </span>
        </div>
        
        <div className="flex items-center gap-2">
          <span className="text-white/70 text-xs hidden sm:inline">
            Code: <span className="text-purple-400 font-mono">{gameState?.room_code || 'XXXX'}</span>
          </span>
          <span className="text-white/70 text-xs sm:text-sm" data-testid="draw-player-count">
            {players.length}/2
          </span>
        </div>
      </div>
      
      {/* Content grows naturally; the screen scrolls when it exceeds the viewport. */}
      <div className="relative z-10 flex flex-col gap-3 sm:gap-4 p-2 sm:p-4">
        <div className={`${isDesktop ? 'mx-auto w-full max-w-[1200px]' : ''} flex-shrink-0 pb-1 sm:pb-3 sm:border-b sm:border-white/5`}>
          <PlayerVideoGrid 
            players={players}
            localStream={localStream}
            remoteStream={remoteStream}
            currentDrawerId={gameState?.current_drawer_id}
            myUserId={userId}
          />
        </div>

        <div className={`${isDesktop ? 'mx-auto grid w-full max-w-[1200px] grid-cols-[210px_minmax(0,1fr)_280px] gap-4' : 'flex flex-col gap-4'}`}>
        {isDesktop && (
          <div className="flex min-h-0 flex-col gap-4">
            <div className="rounded-[1.6rem] border border-[#6f38a7] bg-[#140922]/95 p-4 shadow-[0_0_20px_rgba(168,85,247,0.12)]">
              <div className="mb-3 text-2xl font-semibold text-white">Players</div>
              <div className="space-y-3">
                {players.map((player) => (
                  <div key={`sidebar-${player.user_id}`} className="flex items-center gap-3 rounded-2xl bg-[#1d0c31] px-3 py-2">
                    <div className="h-11 w-11 rounded-full bg-gradient-to-br from-purple-500 to-pink-500 text-white flex items-center justify-center font-bold text-lg">
                      {player.username?.charAt(0)?.toUpperCase() || '?'}
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xl font-medium text-white">{player.username}</div>
                      <div className="mt-1 inline-flex items-center gap-2 rounded-full bg-green-500/15 px-3 py-1 text-sm font-semibold text-green-300">
                        Ready <span className="h-2 w-2 rounded-full bg-green-400" />
                      </div>
                    </div>
                    {player.is_drawer && <span className="text-yellow-300 text-xl">♛</span>}
                  </div>
                ))}
              </div>
            </div>

            <div className="rounded-[1.6rem] border border-[#6f38a7] bg-[#140922]/95 p-4 shadow-[0_0_20px_rgba(168,85,247,0.12)]">
              <div className="mb-3 text-2xl font-semibold text-white">Round Info</div>
              <div className="space-y-3 text-white/85">
                <div>
                  <div className="text-sm uppercase tracking-[0.2em] text-white/45">Drawer</div>
                  <div className="text-xl font-semibold text-white">{gameState?.drawer_username || 'Unknown'}</div>
                </div>
                <div className="flex items-center gap-3 rounded-2xl bg-[#1d0c31] px-3 py-3">
                  <Timer seconds={timeLeft} total={30} />
                  <div>
                    <div className="text-sm uppercase tracking-[0.2em] text-white/45">Round</div>
                    <div className="text-xl font-semibold text-white">{gameState?.current_round || 1}/{gameState?.total_rounds || 2}</div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}

        <div className="draw-game-board flex flex-col gap-3 min-w-0">
          {/* Drawing indicator + word — combined row on mobile */}
          <div className="flex flex-wrap items-center justify-center gap-2 flex-shrink-0">
            <span className="rounded-full bg-[#7e38e9] px-3 py-1 sm:px-5 sm:py-1.5 text-white text-xs sm:text-sm shadow-[0_0_24px_rgba(168,85,247,0.3)]">
              {isDrawer ? 'You are drawing' : `${gameState?.drawer_username || 'Partner'} is drawing`}
            </span>
            {!isDesktop && <Timer seconds={timeLeft} total={30} />}
            {/* Inline word hint on mobile to save vertical space */}
            {!isDesktop && !isDrawer && gameState?.word_hint && (
              <span className="text-white text-lg font-mono tracking-[0.4em]">
                {gameState.word_hint}
              </span>
            )}
            {!isDesktop && isDrawer && gameState?.current_word && (
              <span className="text-white text-sm font-bold">
                Draw: <span className="text-purple-400">{gameState.current_word}</span>
              </span>
            )}
          </div>
          
          {/* Word hint for guessers — desktop only (mobile is inline above) */}
          {isDesktop && !isDrawer && gameState?.word_hint && (
            <div className="flex justify-center">
              <span className="text-white text-2xl font-mono tracking-[0.5em]">
                {gameState.word_hint}
              </span>
            </div>
          )}
          
          {/* Word for drawer — desktop only */}
          {isDesktop && isDrawer && gameState?.current_word && (
            <div className="flex justify-center">
              <span className="text-white text-xl font-bold">
                Draw: <span className="text-purple-400">{gameState.current_word}</span>
              </span>
            </div>
          )}

          {!isDesktop && isDrawer && (
            <ToolsPanel
              isDrawer={isDrawer}
              isMobile={true}
              currentColor={currentColor}
              setCurrentColor={setCurrentColor}
              brushSize={brushSize}
              setBrushSize={setBrushSize}
              tool={tool}
              setTool={setTool}
              onUndo={handleUndo}
              onClear={handleClear}
            />
          )}
          
          {/* Keep the same canvas proportions on every device. */}
          {drawError && <p role="alert" className="text-sm text-red-300">{drawError}</p>}
          <div className="draw-game-canvas relative rounded-xl sm:rounded-[1.8rem] border border-[#7b43b7] bg-[#1b0d30] p-1.5 sm:p-3 overflow-hidden shadow-[0_30px_80px_rgba(10,8,24,0.35)]">
            <DrawingCanvas
              isDrawer={isDrawer}
              strokes={strokes}
              onStroke={handleStroke}
              onUndo={handleUndo}
              onClear={handleClear}
              currentColor={currentColor}
              brushSize={brushSize}
              tool={tool}
            />
          </div>

          {/* Mobile: Chat below canvas — compact, ONLY for guesser */}
          {!isDesktop && !isDrawer && (
            <div className="h-[280px] flex-shrink-0" data-testid="draw-mobile-chat-panel">
              <ChatPanel
                messages={messages}
                onSendMessage={handleSendMessage}
                isDrawer={isDrawer}
                hasGuessed={hasGuessed}
              />
            </div>
          )}
          
          {/* Guess progress — desktop only */}
          {isDesktop && (
          <div className="flex justify-center">
            <GuessProgress 
              guessedCount={gameState?.guessed_count || 0}
              totalGuessers={gameState?.total_guessers || 1}
            />
          </div>
          )}
        </div>
        
        {/* Right sidebar: Tools (drawer only) OR Chat (guesser only) */}
        {isDesktop && <div className="flex min-w-0 flex-col gap-4 w-full">
          {/* Tools — ONLY for drawer */}
          {isDrawer && isDesktop && (
            <ToolsPanel
              isDrawer={isDrawer}
              currentColor={currentColor}
              setCurrentColor={setCurrentColor}
              brushSize={brushSize}
              setBrushSize={setBrushSize}
              tool={tool}
              setTool={setTool}
              onUndo={handleUndo}
              onClear={handleClear}
            />
          )}
          
          {/* Chat — ONLY for guesser */}
          {!isDrawer && (
          <div className="h-[440px]" data-testid="draw-guesser-chat-panel">
              <ChatPanel
                messages={messages}
                onSendMessage={handleSendMessage}
                isDrawer={isDrawer}
                hasGuessed={hasGuessed}
              />
          </div>
          )}
        </div>}
        </div>
      </div>
      
      {/* Bottom bar with actions */}
      <div className="relative z-10 flex flex-col gap-3 border-t border-purple-500/20 p-4 lg:flex-row lg:items-center lg:justify-between">
        {isDrawer && (
          <button
            onClick={handleSkipTurn}
            className="flex items-center justify-center gap-2 rounded-[1.4rem] border border-[#6e38a6] bg-[#140922] px-6 py-3 text-white transition-colors lg:min-w-[190px]"
            data-testid="draw-skip-btn"
          >
            <SkipForward size={18} />
            Skip Turn
          </button>
        )}
        
        {!isDrawer && <div className="hidden lg:block lg:min-w-[190px]" />}

        <div className="flex flex-col items-center gap-2">
          <GuessProgress 
            guessedCount={gameState?.guessed_count || 0}
            totalGuessers={gameState?.total_guessers || 1}
          />
          {showRoundEnd && roundEndData && !showGameEnd && (
            <div className="text-center text-sm text-green-300 shadow-[0_0_18px_rgba(74,222,128,0.15)]">
              {roundEndData.reason === 'all_guessed' 
                ? 'Everyone guessed it!' 
                : roundEndData.reason === 'skipped'
                ? 'Round skipped'
                : 'Time\'s up!'}
            </div>
          )}
        </div>
        
        {showRoundEnd && !showGameEnd && (
          <button
            onClick={handleNextRound}
            className="flex items-center justify-center gap-2 rounded-[1.4rem] bg-gradient-to-r from-[#7b34ea] to-[#b257ff] px-6 py-3 text-white font-semibold transition-all shadow-lg shadow-purple-500/30 lg:min-w-[230px]"
            data-testid="draw-next-round-btn"
          >
            Next Round
            <ArrowRight size={18} />
          </button>
        )}
      </div>
      
      {/* Game End Modal */}
      {showGameEnd && (
        <div className="draw-game-results fixed inset-0 z-[60] flex overflow-y-auto bg-black/80 p-4">
          <div className="m-auto bg-[#1a1a2e] rounded-2xl border border-purple-500/30 p-4 sm:p-8 max-w-md w-full text-center break-words">
            <h2 className="text-3xl font-bold text-white mb-4">Game Over!</h2>
            
            {roundEndData?.winner_username && (
              <div className="mb-6">
                <span className="text-5xl">&#127942;</span>
                <div className="text-sm uppercase tracking-[0.3em] text-white/50 mt-3">Winner</div>
                <div className="text-2xl text-purple-400 font-bold mt-2">
                  Winner: {roundEndData.winner_username}
                </div>
              </div>
            )}
            
            {/* Final scores */}
            <div className="space-y-2 mb-6">
              {Object.entries(roundEndData?.final_scores || {}).map(([playerId, score]) => {
                const player = players.find(p => p.user_id === playerId);
                return (
                  <div key={playerId} className="flex justify-between text-white/80">
                    <span>{player?.username || 'Player'}</span>
                    <span className="font-bold">{score} pts</span>
                  </div>
                );
              })}
            </div>
            
            <div className="flex flex-col gap-3 sm:flex-row">
              <button
                onClick={handleLeaveGame}
                className="flex-1 px-6 py-3 bg-white/10 hover:bg-white/20 rounded-xl text-white transition-colors"
              >
                Leave
              </button>
              <button
                onClick={handlePlayAgain}
                className="flex-1 px-6 py-3 bg-gradient-to-r from-purple-600 to-purple-500 rounded-xl text-white font-semibold"
                data-testid="draw-play-again-btn"
              >
                Play Again
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default memo(DrawGame);
