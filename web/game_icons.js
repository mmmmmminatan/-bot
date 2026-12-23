/* MBOT WEB game icon registry — refreshed nine-game artwork. */
(() => {
  "use strict";
  const version = "20261224-webp-optimized-icons-v13";
  const icons = Object.freeze({});
  window.MBOT_GAME_ICONS = icons;
  function applyGameIcons() {
    const images = Array.from(document.querySelectorAll("img[data-game-icon]"));
    images.forEach((image, index) => {
      const source = icons[image.dataset.gameIcon];
      if (!source) return;

      // Prioritize the first visible lobby row. Deferring these images made
      // the initial screen appear empty on slower mobile connections.
      const aboveFold = index < 6;
      image.loading = aboveFold ? "eager" : "lazy";
      image.decoding = "async";
      image.fetchPriority = index < 3 ? "high" : (aboveFold ? "auto" : "low");

      if (image.dataset.iconApplied !== version) {
        image.dataset.iconApplied = version;
        image.src = source;
      }
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", applyGameIcons, { once: true });
  } else {
    applyGameIcons();
  }
})();