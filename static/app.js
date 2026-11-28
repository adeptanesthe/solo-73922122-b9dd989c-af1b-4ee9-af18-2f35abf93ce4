// 表格中整行留空的行不占单号；单号随录入实时重排。
(function () {
  "use strict";

  var table = document.querySelector(".entry-table");
  if (!table) return;

  var rows = Array.prototype.slice.call(table.querySelectorAll("tbody tr"));

  function isBlank(row) {
    var fields = row.querySelectorAll("select, input");
    for (var i = 0; i < fields.length; i += 1) {
      if (fields[i].value.trim() !== "") return false;
    }
    return true;
  }

  function renumber() {
    var next = 0;
    rows.forEach(function (row) {
      var cell = row.querySelector(".order-no");
      if (isBlank(row)) {
        row.classList.add("blank");
        if (cell) cell.textContent = "";
      } else {
        next += 1;
        row.classList.remove("blank");
        if (cell) cell.textContent = String(next);
      }
    });
  }

  rows.forEach(function (row) {
    row.addEventListener("input", renumber);
    row.addEventListener("change", renumber);
  });

  renumber();
})();
