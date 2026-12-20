/* MBOT WEB game icon registry — refreshed nine-game artwork. */
(() => {
  "use strict";
  const version = "20261221-webp-optimized-icons-v11";
  const icons = Object.freeze({
    royal_jewel_blast: "/game-icon/20261213203047_96330807.jpeg?v=" + version,
    crazy_time: "/game-icon/crazy_time.png?v=" + version,
    highlow: "/game-icon/highlow.png?v=" + version,
    excavation: "/game-icon/excavation_slot.png?v=" + version,
    treasure_hunter: "/game-icon/treasure_hunter.png?v=" + version,
    roulette: "/game-icon/roulette.png?v=" + version,
    blackjack: "/game-icon/blackjack.png?v=" + version,
    plinko: "/game-icon/plinko.png?v=" + version,
    coin_flip: "/game-icon/coin_flip.png?v=" + version,
    cheegyu_slot: "/game-icon/cheegyu_slot.png?v=" + version,
    poker: "/game-icon/poker.png?v=" + version,
    mine: "/game-icon/mine.png?v=" + version,
    chicken_classic_road: "/game-icon/chicken_classic_road.png?v=" + version,
    chicken_road: "/game-icon/chicken_road.png?v=" + version
  });
  window.MBOT_GAME_ICONS = icons;
  function applyGameIcons() {
    document.querySelectorAll("img[data-game-icon]").forEach((image) => {
      const source = icons[image.dataset.gameIcon];
      if (!source) return;
      image.loading = "lazy";
      image.decoding = "async";
      image.fetchPriority = "low";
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