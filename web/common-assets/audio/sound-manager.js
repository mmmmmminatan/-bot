/**
 * Mbet 共通効果音マネージャー
 *
 * 使い方:
 *   MbetSound.play('click');
 *
 * 各ゲームに個別の効果音を置かず、共通素材をここから再生します。
 */
(() => {
  'use strict';

  const sounds = {
    click: '/common-assets/audio/ui-click.mp3'
  };

  const players = new Map();

  function play(name = 'click', options = {}) {
    const src = sounds[name];
    if (!src) {
      console.warn('[MbetSound] Unknown sound:', name);
      return;
    }

    let audio = players.get(name);
    if (!audio) {
      audio = new Audio(src);
      audio.preload = 'auto';
      players.set(name, audio);
    }

    const volume = Number(options.volume ?? 0.65);
    audio.volume = Math.max(0, Math.min(1, volume));
    audio.currentTime = 0;

    const result = audio.play();
    if (result && typeof result.catch === 'function') {
      result.catch((error) => {
        console.warn('[MbetSound] Playback failed:', error);
      });
    }
  }

  window.MbetSound = Object.freeze({ play });
})();
