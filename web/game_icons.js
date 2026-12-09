/* MBOT WEB game icon registry — lobby artwork cache refresh. */
(() => {
  "use strict";
  const version = "20261209-game-icons-v10";
  const icons = Object.freeze({
    blackjack: "/game-icon/IMG_2278.jpeg",
    roulette: "/game-icon/IMG_2274.jpeg",
    plinko: "/game-icon/IMG_2275.jpeg",
    cheegyu_slot: "/game-icon/IMG_2273.jpeg",
    poker: "/game-icon/IMG_2272.jpeg",
    highlow: "/game-icon/IMG_2270.jpeg",
    treasure_hunter: "/game-icon/A2C59185-A679-40CA-BADA-8047D19D038B.jpeg?v=" + version,
    excavation: "/game-icon/excavation_slot.jpg?v=" + version,
    coin_flip: "/game-icon/coin_flip.jpg?v=" + version
  });
  window.MBOT_GAME_ICONS = icons;
  function applyGameIcons() {
    document.querySelectorAll("img[data-game-icon]").forEach((image) => {
      const source = icons[image.dataset.gameIcon];
      if (!source) return;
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