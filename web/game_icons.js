/* MBOT WEB game icon registry — lobby artwork cache refresh. */
(() => {
  "use strict";
  const version = "20261209-lobby-artwork-v6";
  const icons = Object.freeze({
    blackjack: "/assets/game-icons/IMG_2278.jpeg",
    roulette: "/assets/game-icons/IMG_2274.jpeg",
    plinko: "/assets/game-icons/IMG_2275.jpeg",
    cheegyu_slot: "/assets/game-icons/IMG_2273.jpeg",
    poker: "/assets/game-icons/IMG_2272.jpeg",
    highlow: "/assets/game-icons/IMG_2270.jpeg",
    treasure_hunter: "/assets/game-icons/A2C59185-A679-40CA-BADA-8047D19D038B.jpeg?v=" + version,
    excavation: "/assets/game-icons/C40BAA47-9665-4588-A85C-9BB7B5D929E9.png?v=" + version,
    coin_flip: "/6D02533F-BA10-4FE1-BBA5-26CC4D0ACE51.png?v=" + version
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