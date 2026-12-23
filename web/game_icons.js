(() => {
  "use strict";

  // The server converts every image in game-icon-uploads/ to WebP on startup.
  // Fetch the complete manifest so newly added icons appear without editing HTML.
  async function loadUploadedGameIcons() {
    const target = document.querySelector('.game-category[aria-labelledby="otherGamesTitle"] .games');
    if (!target) return;

    try {
      const response = await fetch('/api/game-icons', { cache: 'no-store' });
      if (!response.ok) throw new Error('Could not load uploaded game icons');
      const data = await response.json();
      const icons = Array.isArray(data.icons) ? data.icons : [];

      target.querySelectorAll('[data-uploaded-game-icon]').forEach(card => card.remove());

      icons.forEach((icon, index) => {
        if (!icon || typeof icon.url !== 'string' || !icon.url.startsWith('/game-icon/uploaded/')) return;

        const card = document.createElement('a');
        card.className = 'game';
        card.dataset.category = 'other';
        card.dataset.uploadedGameIcon = 'true';
        card.href = icon.url;
        card.setAttribute('aria-label', '追加ゲームアイコン ' + (index + 1));

        const frame = document.createElement('div');
        frame.className = 'game-icon';
        const image = document.createElement('img');
        image.src = icon.url;
        image.alt = '追加ゲームアイコン ' + (index + 1);
        image.loading = 'lazy';
        image.decoding = 'async';
        frame.appendChild(image);
        card.appendChild(frame);
        target.appendChild(card);
      });

      document.dispatchEvent(new CustomEvent('mbet:game-icons-loaded', {
        detail: { count: icons.length }
      }));
    } catch (error) {
      console.error('[GAME ICONS]', error);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', loadUploadedGameIcons, { once: true });
  } else {
    loadUploadedGameIcons();
  }
})();
