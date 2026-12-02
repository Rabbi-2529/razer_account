/* Month view of order activity, backed by the calendar_events endpoint. */
(function ($) {
  "use strict";

  var config = window.RAZER_CALENDAR || {};

  $(function () {
    var el = document.getElementById("orderCalendar");
    if (!el || typeof FullCalendar === "undefined") {
      return;
    }

    var calendar = new FullCalendar.Calendar(el, {
      initialView: "dayGridMonth",
      height: "auto",
      firstDay: 1,
      headerToolbar: {
        left: "prev,next today",
        center: "title",
        right: "dayGridMonth,dayGridWeek,listMonth"
      },
      buttonText: {
        today: "Today",
        month: "Month",
        week: "Week",
        list: "List"
      },
      noEventsText: "No orders in this period.",
      dayMaxEvents: 4,

      events: {
        url: config.eventsUrl,
        // FullCalendar sends start/end for the visible range; the account,
        // status and type filters ride along so the calendar agrees with the
        // filter bar above it.
        extraParams: function () {
          var extra = {};
          $.each(config.filters || {}, function (key, value) {
            if (value) {
              extra[key] = value;
            }
          });
          return extra;
        },
        failure: function () {
          $(el).html(
            '<div class="alert alert-danger mb-0">' +
              "Could not load calendar data. Check the server log." +
              "</div>"
          );
        }
      },

      eventDidMount: function (info) {
        var p = info.event.extendedProps || {};
        var bits = [p.total + " order(s)"];
        if (p.success) { bits.push(p.success + " success"); }
        if (p.pending) { bits.push(p.pending + " pending"); }
        if (p.failed) { bits.push(p.failed + " failed"); }
        if (p.amount) { bits.push("total " + p.amount); }
        info.el.setAttribute("title", bits.join(" · "));
      },

      // Each event carries a url to the filtered table. Handling the click
      // here keeps it a normal same-tab navigation.
      eventClick: function (info) {
        info.jsEvent.preventDefault();
        if (info.event.url) {
          window.location.href = info.event.url;
        }
      },

      // Clicking empty space on a day still opens that day's (empty) table,
      // which reads better than nothing happening.
      dateClick: function (info) {
        var params = new URLSearchParams();
        $.each(config.filters || {}, function (key, value) {
          if (value) {
            params.set(key, value);
          }
        });
        params.set("date_from", info.dateStr);
        params.set("date_to", info.dateStr);
        window.location.href = config.ordersUrl + "?" + params.toString();
      }
    });

    calendar.render();
  });
})(jQuery);
