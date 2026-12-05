/* Server-side DataTable for the order list, plus the detail modal. */
(function ($) {
  "use strict";

  var config = window.RAZER_ORDERS || {};

  function escapeHtml(value) {
    return $("<div>").text(value === null || value === undefined ? "" : value).html();
  }

  function statusCell(row) {
    var cls = "badge-soft is-" + (row.status_badge || "secondary");
    var html = '<span class="' + cls + '">' + escapeHtml(row.status_text) + "</span>";
    if (row.status_description) {
      html +=
        '<div class="text-muted" style="font-size:11.5px;margin-top:2px;">' +
        escapeHtml(row.status_description) +
        "</div>";
    }
    return html;
  }

  $(function () {
    var $table = $("#ordersTable");
    if (!$table.length) {
      return;
    }

    var table = $table.DataTable({
      serverSide: true,
      processing: true,
      searchDelay: 400,
      deferRender: true,
      pageLength: 25,
      lengthMenu: [
        [10, 25, 50, 100, 250],
        ["10", "25", "50", "100", "250"]
      ],
      order: [[0, "desc"]],
      ajax: {
        url: config.dataUrl,
        // The filter bar lives outside DataTables, so its values ride along
        // on every draw -- including paging and sorting requests.
        data: function (d) {
          $.each(config.filters || {}, function (key, value) {
            if (value) {
              d[key] = value;
            }
          });
        },
        error: function (xhr) {
          $table
            .find("tbody")
            .html(
              '<tr><td colspan="8" class="text-center text-danger py-4">' +
                "Could not load orders (HTTP " +
                xhr.status +
                "). Check the server log." +
                "</td></tr>"
            );
        }
      },
      columns: [
        {
          data: "txn_date",
          render: function (data, type, row) {
            if (type !== "display") {
              return row.txn_date_iso;
            }
            var html = escapeHtml(data);
            if (row.is_today) {
              html += '<span class="today-flag">today</span>';
            }
            return html;
          }
        },
        {
          data: "account",
          render: function (data, type, row) {
            if (type !== "display") {
              return data;
            }
            var html = escapeHtml(data);
            if (row.account_email && row.account_email !== data) {
              html +=
                '<div class="text-muted" style="font-size:11.5px;">' +
                escapeHtml(row.account_email) +
                "</div>";
            }
            return html;
          }
        },
        {
          data: "txn_num",
          render: function (data, type) {
            return type === "display"
              ? '<span class="txn-num">' + escapeHtml(data) + "</span>"
              : data;
          }
        },
        {
          data: "description",
          render: function (data, type) {
            if (type !== "display") {
              return data;
            }
            return (
              '<div class="cell-desc text-truncate" title="' +
              escapeHtml(data) +
              '">' +
              escapeHtml(data) +
              "</div>"
            );
          }
        },
        {
          data: "txn_type",
          render: function (data, type) {
            return type === "display"
              ? '<span class="badge-soft is-secondary">' + escapeHtml(data) + "</span>"
              : data;
          }
        },
        {
          data: "amount",
          className: "text-end amount-cell",
          render: function (data, type, row) {
            if (type !== "display") {
              return data;
            }
            return (
              escapeHtml(data) +
              ' <span class="text-muted" style="font-weight:400;font-size:11.5px;">' +
              escapeHtml(row.currency) +
              "</span>"
            );
          }
        },
        { data: null, orderable: true, render: statusCell },
        {
          data: null,
          orderable: false,
          searchable: false,
          className: "text-end",
          render: function (data, type, row) {
            return (
              '<div class="d-inline-flex gap-1">' +
              '<button type="button" class="btn btn-sm btn-outline-dark js-detail" ' +
              'data-url="' +
              escapeHtml(row.detail_url) +
              '" title="Quick view"><i class="bi bi-eye"></i></button>' +
              '<a class="btn btn-sm btn-outline-secondary" href="' +
              escapeHtml(row.detail_page_url) +
              '" title="Open full detail page"><i class="bi bi-box-arrow-up-right"></i></a>' +
              "</div>"
            );
          }
        }
      ],
      createdRow: function (tr, rowData) {
        if (rowData.is_today) {
          $(tr).addClass("row-today");
        }
      },
      language: {
        search: "",
        searchPlaceholder: "Search transaction, product, account…",
        emptyTable:
          "No orders match this filter. Sync an account, or widen the date range.",
        zeroRecords: "No orders match your search.",
        info: "Showing _START_ to _END_ of _TOTAL_ orders",
        infoEmpty: "No orders",
        infoFiltered: "(filtered from _MAX_ total)",
        lengthMenu: "_MENU_ per page",
        processing: '<span class="spinner-border spinner-border-sm"></span> Loading…'
      }
    });

    // ---- Detail modal ---------------------------------------------------
    var modalEl = document.getElementById("orderModal");
    var modal = modalEl ? new bootstrap.Modal(modalEl) : null;
    var currentUrl = null;

    function renderDetail(payload) {
      var order = payload.order || {};
      var html = '<div class="detail-grid">';
      var pairs = [
        ["Transaction no.", order.txn_num],
        ["Date / time", order.txn_date],
        ["Account", order.account_email],
        ["Description", order.description],
        ["Type", order.txn_type],
        ["Amount", order.amount + " " + (order.currency || "")],
        ["Status", order.status_text],
        ["Status detail", order.status_description],
        ["Payment method", order.payment_method],
        ["Region id", order.region_id],
        ["Last synced", order.synced_at]
      ];
      $.each(pairs, function (_, pair) {
        if (pair[1] === null || pair[1] === undefined || pair[1] === "") {
          return;
        }
        html +=
          '<div class="detail-item"><div class="k">' +
          escapeHtml(pair[0]) +
          '</div><div class="v">' +
          escapeHtml(pair[1]) +
          "</div></div>";
      });
      html += "</div>";

      if (payload.line_items && payload.line_items.length) {
        html +=
          '<hr><h6 class="fw-semibold mb-2">Items</h6>' +
          '<div class="table-responsive"><table class="table table-sm mb-0">' +
          "<thead><tr><th>Product</th><th>Qty</th><th>Amount</th><th>Code</th></tr></thead><tbody>";
        $.each(payload.line_items, function (_, item) {
          html +=
            "<tr><td>" +
            escapeHtml(item.name) +
            "</td><td>" +
            escapeHtml(item.quantity) +
            "</td><td>" +
            escapeHtml(item.amount) +
            '</td><td class="txn-num">' +
            escapeHtml(item.code) +
            "</td></tr>";
        });
        html += "</tbody></table></div>";
      }

      if (payload.detail_error) {
        if (payload.account_online === false) {
          html +=
            '<div class="alert alert-warning mt-3 py-2 mb-0" style="font-size:13px;">' +
            "<strong>Account signed out.</strong> Its Razer session has expired " +
            "(often because the password was changed). Update the password and log " +
            "the account in to read live details, including any voucher / PIN code. " +
            "The synced summary above is still accurate." +
            "</div>";
        } else {
          html +=
            '<div class="alert alert-warning mt-3 py-2 mb-0" style="font-size:13px;">' +
            "<strong>Live detail unavailable:</strong> " +
            escapeHtml(payload.detail_error) +
            "<br>The synced summary above is still accurate." +
            "</div>";
        }
      }

      html +=
        '<hr><h6 class="fw-semibold mb-2">Raw history row</h6>' +
        '<pre class="raw-json">' +
        escapeHtml(JSON.stringify(payload.raw || {}, null, 2)) +
        "</pre>";

      if (payload.detail_raw) {
        html +=
          '<h6 class="fw-semibold mb-2 mt-3">Raw detail payload</h6>' +
          '<pre class="raw-json">' +
          escapeHtml(JSON.stringify(payload.detail_raw, null, 2)) +
          "</pre>";
      }

      $("#orderModalBody").html(html);
    }

    function loadDetail(url) {
      $("#orderModalBody").html(
        '<div class="text-center py-5 text-muted">' +
          '<div class="spinner-border spinner-border-sm me-2"></div>Loading…</div>'
      );
      $.getJSON(url)
        .done(renderDetail)
        .fail(function (xhr) {
          $("#orderModalBody").html(
            '<div class="alert alert-danger mb-0">Could not load this order (HTTP ' +
              xhr.status +
              ").</div>"
          );
        });
    }

    $table.on("click", ".js-detail", function () {
      currentUrl = $(this).data("url");
      if (modal) {
        modal.show();
      }
      loadDetail(currentUrl);
    });

    $("#refreshDetailBtn").on("click", function () {
      if (currentUrl) {
        loadDetail(currentUrl + "?refresh=1");
      }
    });

    // The filter bar deliberately submits the form and reloads rather than
    // redrawing the table in place: the stat tiles above are rendered
    // server-side from the same filter, so a silent table-only redraw would
    // leave the headline numbers describing a different query than the rows
    // below them. The reload resets the table, so there is nothing to do here.
  });
})(jQuery);
