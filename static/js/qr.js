/* Customer ordering helpers (loaded before Alpine initialises). Prices here are display-only;
   the server re-prices every line from the database when adding to cart and placing the order. */
window.itemSheet = function (base, qty, sym) {
  return {
    qty: qty || 1, total: base, valid: true, msg: "",
    fmt: function (v) { return sym + (Math.round(v * 100) / 100).toLocaleString(); },
    recalc: function () {
      var f = this.$el, unit = base, ok = true, msg = "";
      var v = f.querySelector("input[name=variation_id]:checked");
      if (v) unit = parseFloat(v.dataset.price);
      f.querySelectorAll("fieldset[data-max]").forEach(function (fs) {
        var checked = fs.querySelectorAll("input:checked"), max = +fs.dataset.max, min = +fs.dataset.min;
        checked.forEach(function (c) { unit += parseFloat(c.dataset.price || 0); });
        if (max > 0) fs.querySelectorAll("input[type=checkbox]").forEach(function (c) { c.disabled = !c.checked && checked.length >= max; });
        if (checked.length < min) { ok = false; msg = "Choose " + fs.dataset.name; }
      });
      this.total = unit * this.qty; this.valid = ok; this.msg = msg;
    }
  };
};
