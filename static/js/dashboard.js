/* Shared dashboard behaviour: sidebar, Select2, and busy-button feedback. */
(function ($) {
  "use strict";

  $(function () {
    // ---- Mobile sidebar -------------------------------------------------
    var $sidebar = $("#appSidebar");
    $("#sidebarToggle").on("click", function (e) {
      e.stopPropagation();
      $sidebar.toggleClass("is-open");
    });
    $(document).on("click", function (e) {
      if (
        $sidebar.hasClass("is-open") &&
        !$(e.target).closest("#appSidebar, #sidebarToggle").length
      ) {
        $sidebar.removeClass("is-open");
      }
    });

    // ---- Select2 --------------------------------------------------------
    // Any <select class="select2"> gets the Bootstrap 5 theme. Short lists do
    // not need a search box, so it only appears once there is enough to scan.
    $("select.select2").each(function () {
      var $el = $(this);
      var optionCount = $el.find("option").length;
      $el.select2({
        theme: "bootstrap-5",
        width: "100%",
        placeholder: $el.data("placeholder") || $el.find("option:first").text(),
        allowClear: Boolean($el.data("allow-clear")),
        minimumResultsForSearch: optionCount > 8 ? 0 : Infinity
      });
    });

    // ---- Busy buttons ---------------------------------------------------
    // A Razer login or sync runs inline and can take a while; without this the
    // page looks frozen and people click again, starting a second run.
    $("form[data-busy]").on("submit", function () {
      var $btn = $(this).find('button[type="submit"]');
      if ($btn.prop("disabled")) {
        return false;
      }
      var busyText = $btn.data("busy-text") || "Working…";
      $btn.data("original-html", $btn.html());
      $btn
        .prop("disabled", true)
        .html(
          '<span class="spinner-border spinner-border-sm me-1"></span>' + busyText
        );
    });

    // Auto-dismiss success messages; leave errors on screen to be read.
    window.setTimeout(function () {
      $(".message-stack .alert-success").each(function () {
        var alert = bootstrap.Alert.getOrCreateInstance(this);
        alert.close();
      });
    }, 6000);
  });
})(jQuery);
