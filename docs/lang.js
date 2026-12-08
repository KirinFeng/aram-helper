// 中英文切换：?lang=zh / ?lang=en 优先，其次是上次选的，最后看浏览器语言。
// 放在 <head> 里同步加载，页面画出来之前就定好语言，不会闪一下另一种语言。
(function () {
  var root = document.documentElement;
  function pick() {
    var q = new URLSearchParams(location.search).get("lang");
    var saved = null;
    try { saved = localStorage.getItem("lang"); } catch (e) {}
    var l = q || saved || ((navigator.language || "").toLowerCase().indexOf("zh") === 0 ? "zh" : "en");
    return l === "en" ? "en" : "zh";
  }
  function apply(l) {
    root.classList.remove("lang-zh", "lang-en");
    root.classList.add("lang-" + l);
    root.lang = l === "zh" ? "zh-CN" : "en";
    var t = root.getAttribute("data-title-" + l);
    if (t) document.title = t;
  }
  window.setLang = function (l) {
    try { localStorage.setItem("lang", l); } catch (e) {}
    apply(l);
    var u = new URL(location.href);
    u.searchParams.set("lang", l);
    history.replaceState(null, "", u);
  };
  apply(pick());
})();
