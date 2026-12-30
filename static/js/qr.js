/* Customer ordering helpers (loaded before Alpine initialises). Prices here are display-only;
   the server re-prices every line from the database when adding to cart and placing the order. */
window.itemSheet = function (base, qty, sym) {
  var basePrice = Number(base);
  if (!isFinite(basePrice)) basePrice = 0;
  var initialQty = Math.max(1, parseInt(qty, 10) || 1);
  return {
    qty: initialQty, total: basePrice * initialQty, valid: true, msg: "",
    fmt: function (v) {
      var num = Number(v);
      if (!isFinite(num)) num = 0;
      return (sym || "") + (Math.round(num * 100) / 100).toLocaleString();
    },
    recalc: function () {
      var f = this.$el, unit = basePrice, ok = true, msg = "";
      var v = f.querySelector("input[name=variation_id]:checked");
      if (v) {
        var vp = parseFloat(v.dataset.price);
        if (isFinite(vp)) unit = vp;
      }
      f.querySelectorAll("fieldset[data-max]").forEach(function (fs) {
        var checked = fs.querySelectorAll("input:checked");
        var max = parseInt(fs.dataset.max, 10) || 0;
        var min = parseInt(fs.dataset.min, 10) || 0;
        checked.forEach(function (c) {
          var cp = parseFloat(c.dataset.price);
          if (isFinite(cp)) unit += cp;
        });
        if (max > 0) fs.querySelectorAll("input[type=checkbox]").forEach(function (c) { c.disabled = !c.checked && checked.length >= max; });
        if (checked.length < min) { ok = false; msg = "Choose " + (fs.dataset.name || "required options"); }
      });
      var safeQty = Math.max(1, parseInt(this.qty, 10) || 1);
      this.qty = safeQty;
      this.total = unit * safeQty; this.valid = ok; this.msg = msg;
    }
  };
};
