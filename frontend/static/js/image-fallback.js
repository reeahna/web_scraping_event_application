/* Hide event pictures that fail to load.
 *
 * Event pictures come from each source's own site, and a source can move or
 * delete one after Bulletin imported it. The browser then draws a broken-image
 * icon in an empty box. This removes the picture's box instead, so the card or
 * page looks the same as an event that never had a picture (the text takes the
 * full width).
 *
 * Loaded with defer, so a picture can fail before this runs: those are found
 * by checking every picture once at start, and later failures (lazy pictures
 * further down the page) by one error listener on the document. Error events
 * do not bubble, so the listener uses the capture phase.
 */
(function () {
  "use strict";

  var BOXES = ".event-card-image, .event-detail-image, .saved-item-thumb";

  function hide(img) {
    var box = img.closest(BOXES);
    if (!box) {
      return;
    }
    // The event page lays out differently with no picture.
    var feature = box.closest(".event-feature");
    if (feature) {
      feature.classList.add("event-feature-noimage");
    }
    box.remove();
  }

  document.addEventListener(
    "error",
    function (e) {
      if (e.target && e.target.tagName === "IMG") {
        hide(e.target);
      }
    },
    true
  );

  var imgs = document.querySelectorAll(
    ".event-card-image img, .event-detail-image img, .saved-item-thumb img"
  );
  for (var i = 0; i < imgs.length; i++) {
    // complete with no width means the browser tried and failed; a lazy
    // picture that has not started loading yet is not complete.
    if (imgs[i].complete && imgs[i].naturalWidth === 0) {
      hide(imgs[i]);
    }
  }
})();
