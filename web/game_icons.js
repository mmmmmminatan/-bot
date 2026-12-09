/* MBOT WEB game icon registry — all eight lobby icons are managed here. */
(() => {
  "use strict";

  const icons = Object.freeze({
    blackjack: "/IMG_2278.jpeg",
    roulette: "/IMG_2274.jpeg",
    plinko: "/IMG_2275.jpeg",
    cheegyu_slot: "/IMG_2273.jpeg",
    poker: "/IMG_2272.jpeg",
    highlow: "/IMG_2270.jpeg",
    treasure_hunter: "/A2C59185-A679-40CA-BADA-8047D19D038B.jpeg?v=20261209-treasure-hunter-r2",
    excavation: "/C40BAA47-9665-4588-A85C-9BB7B5D929E9.png?v=20261209-orange-excavation-r2",
    coin_flip: "/6D02533F-BA10-4FE1-BBA5-26CC4D0ACE51.png?v=20261209-coin-flip-r2"
  });

  window.MBOT_GAME_ICONS = icons;

  function applyGameIcons() {
    document.querySelectorAll("img[data-game-icon]").forEach((image) => {
      const key = image.dataset.gameIcon;
      const source = icons[key];
      if (source) image.src = source;
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", applyGameIcons, { once: true });
  } else {
    applyGameIcons();
  }
})();
