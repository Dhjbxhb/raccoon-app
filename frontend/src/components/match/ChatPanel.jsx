import React, { useState, useLayoutEffect, useEffect, useRef, useCallback, memo } from 'react';
import { Send, MessageCircle, X, ChevronDown, AlertCircle, RefreshCw, Check, Clock } from 'lucide-react';
import '@/styles/chat.css';

/**
 * Message Status Icons
 */
const MessageStatusIcon = ({ status }) => {
  switch (status) {
    case 'sending':
      return <Clock size={12} className="text-gray-400 animate-pulse" />;
    case 'delivered':
      return <Check size={12} className="text-green-400" />;
    case 'failed':
      return <AlertCircle size={12} className="text-red-400" />;
    default:
      return null;
  }
};

function formatTime(timestamp) {
  if (!timestamp) return '';
  return new Date(timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

const MessageRows = memo(function MessageRows({ messages, currentUserId, onRetryMessage }) {
  return messages.map((msg, index) => {
    const isOwn = msg.sender_id === currentUserId;
    const showTime = index === 0 ||
      (index > 0 && new Date(msg.timestamp) - new Date(messages[index - 1].timestamp) > 300000);
    const isFailed = msg.status === 'failed';
    const isSending = msg.status === 'sending';

    return (
      <div key={msg.temp_id || msg.message_id || index}>
        {showTime && (
          <div className="chat-panel__timestamp">
            {formatTime(msg.timestamp)}
          </div>
        )}
        <div
          className={`chat-panel__message ${isOwn ? 'chat-panel__message--own' : 'chat-panel__message--partner'} ${isFailed ? 'chat-panel__message--failed' : ''} ${isSending ? 'chat-panel__message--sending' : ''}`}
          data-testid={`message-${index}`}
          data-status={msg.status}
        >
          <div className="chat-panel__bubble-wrapper">
            <div className={`chat-panel__bubble ${isFailed ? 'chat-panel__bubble--failed' : ''}`}>
              {msg.content}
            </div>

            {/* Status indicator for own messages */}
            {isOwn && (
              <div className="chat-panel__status">
                <MessageStatusIcon status={msg.status} />
              </div>
            )}

            {/* Retry button for failed messages */}
            {isFailed && isOwn && msg.retryable !== false && (
              <button
                onClick={() => onRetryMessage?.(msg.temp_id)}
                className="chat-panel__retry"
                title="Retry sending"
                aria-label="Retry sending"
                data-testid={`retry-${index}`}
              >
                <RefreshCw size={14} />
              </button>
            )}
          </div>

          {/* Error message */}
          {isFailed && msg.error && (
            <div className="chat-panel__error">
              {msg.error}
            </div>
          )}
        </div>
      </div>
    );
  });
});

/**
 * ChatPanel - Premium real-time chat for match sessions
 *
 * Features:
 * - Real-time messages via WebSocket
 * - Optimistic UI with status indicators
 * - Message retry on failure
 * - Typing indicators
 * - Auto-scroll with "new message" button
 * - Mobile keyboard handling
 * - Collapsible on mobile
 */
const ChatPanel = ({
  messages = [],
  partnerTyping = false,
  partnerUsername = 'Stranger',
  onSendMessage,
  onRetryMessage,
  onTypingStart,
  onTypingStop,
  currentUserId,
  onToggle,
  disabled = false
}) => {
  const [inputValue, setInputValue] = useState('');
  const [isTyping, setIsTyping] = useState(false);
  const [showScrollButton, setShowScrollButton] = useState(false);
  const [unreadCount, setUnreadCount] = useState(0);

  const messagesContainerRef = useRef(null);
  const typingTimeoutRef = useRef(null);
  const followLatest = useRef(true);
  const previousMessages = useRef([]);

  const scrollToBottom = useCallback(() => {
    const list = messagesContainerRef.current;
    // A queued resize can arrive after the chat has unmounted.
    if (!list) return;
    list.scrollTop = list.scrollHeight;
    followLatest.current = true;
    setShowScrollButton(false);
    setUnreadCount(0);
  }, []);

  useLayoutEffect(() => {
    const previous = previousMessages.current;
    previousMessages.current = messages;
    if (followLatest.current || !messages.length) {
      scrollToBottom();
    } else if (previous !== messages) {
      const known = new Set(previous.map(msg => msg.message_id));
      const incoming = messages.filter(msg => msg.sender_id !== currentUserId && !known.has(msg.message_id));
      if (incoming.length) setUnreadCount(count => count + incoming.length);
    }
  }, [messages, currentUserId, scrollToBottom]);

  useLayoutEffect(() => {
    const list = messagesContainerRef.current;
    if (!list || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      if (followLatest.current) scrollToBottom();
    });
    observer.observe(list);
    return () => observer.disconnect();
  }, [scrollToBottom]);

  const handleScroll = ({ currentTarget: list }) => {
    const nearEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 32;
    followLatest.current = nearEnd;
    setShowScrollButton(!nearEnd);
    if (nearEnd) setUnreadCount(0);
  };

  // Handle typing with debounce
  const handleInputChange = useCallback((e) => {
    const value = e.target.value;
    setInputValue(value);

    // Start typing indicator
    if (value.trim() && !isTyping) {
      setIsTyping(true);
      onTypingStart?.();
    }

    // Clear existing timeout
    if (typingTimeoutRef.current) {
      clearTimeout(typingTimeoutRef.current);
    }

    // Stop typing after 1.5 seconds of inactivity
    typingTimeoutRef.current = setTimeout(() => {
      if (value.trim() || isTyping) {
        setIsTyping(false);
        onTypingStop?.();
      }
    }, 1500);
  }, [isTyping, onTypingStart, onTypingStop]);

  // Handle send message
  const handleSend = useCallback((e) => {
    e?.preventDefault();

    const content = inputValue.trim();
    if (!content || disabled) return;

    onSendMessage?.(content);
    setInputValue('');
    setIsTyping(false);
    onTypingStop?.();

    // Clear typing timeout
    if (typingTimeoutRef.current) {
      clearTimeout(typingTimeoutRef.current);
    }

    scrollToBottom();
  }, [inputValue, disabled, onSendMessage, onTypingStop, scrollToBottom]);

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      if (typingTimeoutRef.current) {
        clearTimeout(typingTimeoutRef.current);
      }
    };
  }, []);

  return (
    <div className="chat-panel"
      data-testid="chat-panel"
    >
      {/* Header */}
      <div className="chat-panel__header">
        <div className="chat-panel__header-content">
          <MessageCircle size={16} className="text-purple-400" />
          <span className="chat-panel__title">Chat</span>
          <span className="chat-panel__count">{partnerTyping ? 'Typing...' : partnerUsername}</span>
        </div>
        {onToggle && (
          <button
            onClick={onToggle}
            className="chat-panel__close"
            aria-label="Close chat"
            data-testid="chat-close"
          >
            <X size={18} />
          </button>
        )}
      </div>

      {/* Messages */}
      <div
        ref={messagesContainerRef}
        role="log"
        aria-label="Chat messages"
        className="chat-panel__messages"
        onScroll={handleScroll}
      >
        {messages.length === 0 ? (
          <div className="chat-panel__empty">
            <MessageCircle size={32} className="text-white/20" />
            <p>No messages yet</p>
            <span>Say hello to {partnerUsername}!</span>
          </div>
        ) : (
          <MessageRows messages={messages} currentUserId={currentUserId} onRetryMessage={onRetryMessage} />
        )}
      </div>

      {/* Scroll to bottom button */}
      {showScrollButton && (
        <button
          onClick={scrollToBottom}
          className="chat-panel__scroll-btn"
          aria-label="Jump to latest messages"
          data-testid="scroll-to-bottom"
        >
          <ChevronDown size={16} />
          {unreadCount > 0 && (
            <span className="chat-panel__scroll-count">{unreadCount} new</span>
          )}
        </button>
      )}

      {/* Input */}
      <form onSubmit={handleSend} className="chat-panel__input-container">
        <input
          aria-label="Message"
          disabled={disabled}
          type="text"
          value={inputValue}
          onChange={handleInputChange}
          placeholder="Type a message..."
          className="chat-panel__input"
          maxLength={500}
          data-testid="chat-input"
        />
        <button
          type="submit"
          aria-label="Send message"
          disabled={disabled || !inputValue.trim()}
          className="chat-panel__send"
          data-testid="chat-send"
        >
          <Send size={18} />
        </button>
      </form>
    </div>
  );
};

export default ChatPanel;
