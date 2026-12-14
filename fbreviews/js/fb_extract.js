// Facebook Page "Reviews" (recommendations) extractor. Evaluated in the page by the browser-use agent:
//   js(open('fb_extract.js').read() + "\n__fbx.scroll(" + json.dumps(opts) + ")")   -> loads more, expands replies
//   js(open('fb_extract.js').read() + "\n__fbx.extract(" + json.dumps(opts) + ")")  -> {reviews, diagnostics}
// opts: {pageName, brand, maxReviews, steps, delayMs}
// Language-agnostic where possible (structure + ARIA), with keyword lists for en/bg and common EU languages.
//
// Repairable: every internal call goes through the returned object F (= window.__fbx), and the keyword patterns /
// selectors live in F.re / F.sel. When Facebook changes its UI, an override script (fb_extract_override.js in the
// agent workspace, loaded right after this file by the skill's helpers) can replace any part, e.g.
//   __fbx.sel.unit = '[data-pagelet^="Review"]';  __fbx.re.POS = /(recommends|препоръчва|new phrase)/i;
//   __fbx.reviewTotal = function () { ... };      __fbx.parsePost = function (P, opts) { ... same output keys ... };
// pageState() (login / checkpoint detection) is always taken from this bundled file, never from an override.
window.__fbx = (function () {
  var F = {};
  var sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };

  var EXPAND = new RegExp('^(' + [
    'see more', 'read more', 'вижте повече', 'вижте още', '(… |…)?see \\d+ more', '(… |…)?вижте още \\d+', 'покажи повече', 'показване на още', 'view more comments', 'view previous comments', 'view more replies', 'view all \\d+ replies',
    'view \\d+ (more )?repl(y|ies)', '\\d+ repl(y|ies)', 'view 1 reply', 'more replies',
    'виж още', 'виж още коментари', 'виж предишните коментари', 'виж още отговори', 'виж всички \\d+ отговора',
    'виж \\d+ (още )?отговор(а)?', '\\d+ отговор(а)?', 'виж 1 отговор', 'още отговори',
    'ver más', 'ver \\d+ respuestas?', 'voir plus', 'afficher plus', 'mehr anzeigen', 'vedi altro', 'mostrar mais',
    'ver mais', 'zobacz więcej', 'vezi mai mult', 'δείτε περισσότερα', 'daha fazla gör'
  ].join('|') + ')( …|…|\\.\\.\\.)?$', 'i');

  var COMMENT_LABEL = /^(comment|reply|коментар|отговор|comentario|respuesta|commentaire|réponse|kommentar|antwort|commento|risposta|comentário|resposta|komentarz|odpowiedź|comentariu|răspuns|σχόλιο|απάντηση|yorum|yanıt)/i;
  var NEG = /(doesn['’]t recommend|does not recommend|не препоръчва|no recomienda|ne recommande pas|empfiehlt .{0,40}nicht|non consiglia|não recomenda|nie poleca|nu recomandă|δεν προτείνει|önermiyor)/i;
  var POS = /(recommends|препоръчва|recomienda|recommande|empfiehlt|consiglia|recomenda|poleca|recomandă|προτείνει|öneriyor)/i;
  var UI_NOISE = /^(like|reply|share|харесва(м|не)?|отговор(и)?|сподели|see translation|виж превода|вижте превода|see original|вижте оригинала|rate this translation|оценете превода|author|автор|top fan|топ фен|edited|редактирано|follow|последвай|\d+[smhdwy]|\d+ ?(мин|ч|д|с|г)\.?)$/i;
  var COMMENT_COUNT = /(\d+)\s*(коментар|comment|comentario|commentaire|kommentar|commento|komentarz|comentário|σχόλι|yorum)/i;
  var POST_LINK = /(\/posts\/|story_fbid=|\/permalink\/|\/reviews\/|pfbid|\/activity\/|multi_permalinks)/;

  function txt(el) { return ((el && (el.innerText || el.textContent)) || '').replace(/\s+\n/g, '\n').trim(); }

  function clickExpanders() {
    var n = 0;
    var els = document.querySelectorAll('div[role="button"], span[role="button"], a[role="button"]');
    for (var i = 0; i < els.length; i++) {
      var t = txt(els[i]);
      if (t && t.length < 60 && F.re.EXPAND.test(t)) {
        try { els[i].click(); n++; } catch (e) { /* detached */ }
      }
    }
    return n;
  }

  function isCommentEl(a) { return F.re.COMMENT_LABEL.test((a.getAttribute('aria-label') || '').trim()); }

  // Never the account's own panels: the docked Messenger chats ("Съобщението е изпратено ... от Todor") have
  // [aria-posinset] / [role=article] units too and were read as reviews (Wagamama UK) — private messages, not data.
  var CHAT = '[role="complementary"], [role="navigation"], [role="banner"], [aria-label*="Messenger" i], ' +
             '[aria-label*="Чат" i], [aria-label*="Chat" i], [data-testid*="mwchat" i]';   // not .__fb-dark-mode: dark theme puts it on <html>
  var CHAT_TEXT = /Съобщението (не е възстановено|е изпратено)|Message (not restored|sent)\b/i;
  function notChat(u) { return !(u.closest && u.closest(CHAT)) && !CHAT_TEXT.test((u.innerText || '').slice(0, 300)); }

  // Top-level review containers: inside the Page's [role=main] when it has them, never in the chat panels.
  function posts() {
    var roots = [document.querySelector('[role="main"]'), document];
    for (var r = 0; r < roots.length; r++) {
      if (!roots[r]) continue;
      var units = Array.prototype.slice.call(roots[r].querySelectorAll(F.sel.unit)).filter(notChat);
      if (units.length) return units;
    }
    var fresh = newLayoutReviewEls();
    if (fresh.length) return fresh;
    var arts = Array.prototype.slice.call(document.querySelectorAll(F.sel.article)).filter(notChat);
    return arts.filter(function (a) {
      return !F.isCommentEl(a) && !(a.parentElement && a.parentElement.closest('[role="article"]'));
    });
  }

  // Dec 2026: review units have neither aria-posinset nor role=article ([role=article] is left only on comments).
  // Each review is a [data-virtualized] box of the list — also one with no text ("X recommends Y" only, no message
  // box: 11 of the 15 on Kaufland Sandanski) and an empty placeholder still loading.
  function newLayoutReviewEls() {
    var root = document.querySelector('[role="main"]');
    if (!root) return [];
    return Array.prototype.filter.call(root.querySelectorAll('[data-virtualized]'), function (u) {
      if (u.closest('[role="article"]') || !notChat(u)) return false;
      if (u.parentElement && u.parentElement.closest('[data-virtualized]')) return false;   // the outer box only
      var t = (u.innerText || '').slice(0, 400);
      return !t.trim() || F.re.POS.test(t) || F.re.NEG.test(t);
    });
  }
  function isNewReview(P) { return P.getAttribute('role') !== 'article' && !P.hasAttribute('aria-posinset'); }

  function commentSet(P) {
    var set = new Set();
    var arts = P.querySelectorAll('[role="article"]');
    var top = null;
    for (var i = 0; i < arts.length; i++) {
      var a = arts[i];
      if (F.isCommentEl(a)) { set.add(a); continue; }
      if (!top) { top = a; continue; }               // the review's own article inside a feed unit
      if (top.contains(a) || P === a) set.add(a);    // unlabeled nested article = a comment
    }
    return set;
  }

  function ownerComment(n, P, set) {
    var x = n;
    while (x && x !== P) { if (set.has(x)) return x; x = x.parentElement; }
    return null;
  }

  function cleanUrl(href) {
    if (!href) return null;
    try {
      var u = new URL(href, location.href);
      var keep = ['story_fbid', 'id', 'comment_id', 'reply_comment_id', 'fbid'];
      var q = new URLSearchParams();
      keep.forEach(function (k) { if (u.searchParams.get(k)) q.set(k, u.searchParams.get(k)); });
      var s = q.toString();
      return u.origin + u.pathname + (s ? '?' + s : '');
    } catch (e) { return href; }
  }

  function textBlocks(root, exclude) {
    var out = [];
    var seen = new Set();
    var blocks = root.querySelectorAll(F.sel.textBlock);
    for (var i = 0; i < blocks.length; i++) {
      var b = blocks[i];
      if (exclude(b)) continue;
      // keep the outermost dir=auto block only
      var p = b.parentElement && b.parentElement.closest('[dir="auto"]');
      if (p && root.contains(p) && !exclude(p)) continue;
      if (b.closest('h2, h3, h4, a[role="link"]')) continue;
      var t = txt(b);
      if (!t || F.re.UI_NOISE.test(t) || seen.has(t)) continue;
      seen.add(t);
      out.push(t);
    }
    return out;
  }

  var REPLY_LABEL = /^(reply|отговор|respuesta|réponse|antwort|risposta|resposta|odpowiedź|răspuns|απάντηση|yanıt)/i;
  var TIME_TXT = /^(\d+\s*\S{0,10}\.?|(преди|hace|il y a|vor) .+|.+ ago|just now|сега|вчера|yesterday|\d{1,2}\s+\S+(\s+\d{4})?(\s*г\.)?)$/i;

  function labelAuthor(C) {
    var label = (C.getAttribute('aria-label') || '').trim();
    if (!F.re.COMMENT_LABEL.test(label)) return null;
    var rest = label.replace(F.re.COMMENT_LABEL, '').replace(/^\s*(by|от|de|par|von|di|przez|από|tarafından)\s+/i, '');
    return rest.split(/\s+(?=\d|on |about |преди |hace |il y a |vor |vorgestern|yesterday|вчера|на коментар|to \S+.{0,40}comment|replying to )/i)[0].trim() || null;
  }

  function parseComment(C, P, set) {
    var inner = function (n) { return ownerComment(n, P, set) !== C; };
    var author = F.labelAuthor(C), date = null, permalink = null, linkAuthor = null;
    var links = C.querySelectorAll('a[href]');
    for (var i = 0; i < links.length; i++) {
      var a = links[i];
      if (inner(a)) continue;
      var href = a.getAttribute('href') || '';
      var t = txt(a);
      if (!t) continue;
      var isTime = F.re.TIME_TXT.test(t) && t !== author;
      if (/comment_id=/.test(href) && isTime) {
        if (!date) { date = t; permalink = F.cleanUrl(href); }
      } else if (!linkAuthor && t.length < 120 && !isTime && !/hashtag|\/photo/.test(href)) {
        linkAuthor = t;
        if (!permalink && /comment_id=/.test(href)) permalink = F.cleanUrl(href);
      }
    }
    author = author || linkAuthor;
    var texts = F.textBlocks(C, inner).filter(function (t) { return t !== author && !F.re.TIME_TXT.test(t); });
    // Facebook puts a badge ("от автора" / "Author") before the text and "… Вижте повече" after a cut-off preview.
    var joined = texts.join('\n')
      .replace(/^(от автора|автор|author|by the author|top fan|топ фен)\s*/i, '');
    var truncated = /(…|\.\.\.)?\s*(вижте повече|виж още|see more|read more)\s*$/i.test(joined);
    joined = joined.replace(/\s*(…|\.\.\.)?\s*(вижте повече|виж още|see more|read more)\s*$/i, '').trim();
    var depth = 0, x = C;
    while (x && x !== P) { if (set.has(x)) depth++; x = x.parentElement; }
    if (F.re.REPLY_LABEL.test((C.getAttribute('aria-label') || '').trim())) depth = Math.max(depth, 2);
    var full = txt(C);
    return {
      author: author,
      text: joined,
      truncated: truncated,
      date_text: date,
      permalink: permalink,
      depth: Math.max(1, depth),
      author_badge: /(^|\n)(author|автор|autor|auteur|autore)(\n|$)/i.test(full)
    };
  }

  function parsePost(P, opts) {
    var set = F.commentSet(P);
    var own = function (n) { return ownerComment(n, P, set) !== null; }; // true => excluded (inside a comment)
    var header = null;
    var hs = P.querySelectorAll('h2, h3, h4, strong');
    for (var i = 0; i < hs.length; i++) { if (!own(hs[i]) && txt(hs[i])) { header = hs[i]; break; } }
    var headerText = txt(header);
    var reviewer = null;
    if (header) {
      var ha = header.querySelector('a');
      reviewer = txt(ha) || headerText.split(/\s+(recommends|doesn|does not|препоръчва|не препоръчва)/i)[0] || null;
    }
    // The verdict is in the header line ("X recommends Page"); fall back to the first lines of the unit.
    var headScan = (F.re.NEG.test(headerText) || F.re.POS.test(headerText)) ? headerText : txt(P).slice(0, 300);
    var recommends = F.re.NEG.test(headScan) ? false : (F.re.POS.test(headScan) ? true : null);
    var rating = null;
    var rm = headScan.match(/(\d)\s*(star|звезд|estrella|étoile|stern|stell)/i);
    if (rm) rating = parseInt(rm[1], 10);

    var msgEl = P.querySelector(F.sel.message);
    var text = msgEl && !own(msgEl) ? txt(msgEl) : null;
    if (!text) {
      text = F.textBlocks(P, function (n) { return own(n) || (header && header.contains(n)); })
        .filter(function (t) { return t !== headerText && t !== reviewer; })
        .join('\n') || null;
    }

    var date = null, permalink = null;
    var links = P.querySelectorAll('a[href]');
    for (var j = 0; j < links.length; j++) {
      var a = links[j];
      if (own(a)) continue;
      var href = a.getAttribute('href') || '';
      if (F.re.POST_LINK.test(href) && !/comment_id=/.test(href)) {
        var t = txt(a) || a.getAttribute('aria-label');
        if (t && t.length < 60) { date = t; permalink = F.cleanUrl(href); break; }
        if (!permalink) permalink = F.cleanUrl(href);
      }
    }

    var replies = [];
    set.forEach(function (C) {
      var c = F.parseComment(C, P, set);
      if (c.text || c.author) replies.push(c);
    });
    // How many comments Facebook says the review has ("2 коментара", aria-label "..., 2 comments").
    var commentCount = null;
    var cands = P.querySelectorAll('[aria-label], div[role="button"], span[role="button"], span');
    for (var m = 0; m < cands.length && commentCount === null; m++) {
      if (own(cands[m])) continue;
      var lab = (cands[m].getAttribute('aria-label') || '') + ' ' + (cands[m].children.length ? '' : txt(cands[m]));
      var cm = lab.match(F.re.COMMENT_COUNT);
      if (cm) commentCount = parseInt(cm[1], 10);
    }
    if (text) text = text.replace(/\s*(вижте по-малко|виж по-малко|see less|вижте превода|see translation)\s*$/i, '').trim();
    // the new layout pads units with hidden "Facebook" lines: a review with no message has no text
    if (text) text = text.split('\n').filter(function (l) { return !/^\s*facebook\s*$/i.test(l); }).join('\n').trim() || null;
    // Extra details shown on the review itself: exact date-time, tags ("Kid friendly · Fast delivery"), reactions,
    // photos. Read from the review's own lines (comments excluded).
    var plines = [];
    (function () {
      var all = txt(P).split('\n').map(function (l) { return l.trim(); }).filter(Boolean);
      for (var q = 0; q < all.length; q++) {
        if (/^(коментиране като|comment as|напишете коментар|write a comment)/i.test(all[q])) break;
        plines.push(all[q]);
      }
    })();
    var dateFull = P.getAttribute('data-fbx-date') || null;
    if (P.getAttribute('data-fbx-href')) permalink = P.getAttribute('data-fbx-href');
    for (var d = 0; d < Math.min(plines.length, 8) && !dateFull; d++) {
      if (/^(понеделник|вторник|сряда|четвъртък|петък|събота|неделя|monday|tuesday|wednesday|thursday|friday|saturday|sunday),\s/i.test(plines[d])) { dateFull = plines[d]; break; }
    }
    var tags = [];
    if (text) {
      var lastText = text.split('\n').map(function (l) { return l.trim(); }).filter(Boolean).pop();
      var ti = plines.lastIndexOf(lastText);
      if (ti >= 0) {
        for (var u = ti + 1; u < plines.length; u++) {
          var tl = plines[u];
          if (/^\d[\d\s.,]*$/.test(tl)) break;                 // counters start: reactions / comments
          if (tl === '·' || F.re.UI_NOISE.test(tl) || /^(…\s*)?(see \d+ more|вижте още \d+)/i.test(tl)) continue;
          if (tl.length <= 40 && !/[.!?:]$/.test(tl)) tags.push(tl.replace(/^·\s*|\s*·$/g, '')); else break;
        }
      }
    }
    var reactions = null;
    var rl = Array.prototype.slice.call(P.querySelectorAll('[aria-label]')).filter(function (e) { return !own(e); });
    for (var w = 0; w < rl.length && reactions === null; w++) {
      var lab2 = rl[w].getAttribute('aria-label') || '';
      var rm2 = lab2.match(/^(харесване|like|всички реакции|all reactions|реакции|reactions)\s*:\s*(\d[\d\s.,]*)/i);
      if (rm2) reactions = parseInt(rm2[2].replace(/[^\d]/g, ''), 10);
      else if (/^(реагирайте с харесване|react with like|like)/i.test(lab2) && /^\d+$/.test(txt(rl[w]))) reactions = parseInt(txt(rl[w]), 10);
    }
    var photos = Array.prototype.filter.call(P.querySelectorAll('img'), function (im) {
      return !own(im) && (im.naturalHeight || im.height || 0) >= 120 && !/emoji|rsrc\.php/.test(im.src || '');
    }).length;
    return {
      date_full: dateFull,
      tags: tags,
      reactions: reactions,
      photos: photos,
      comment_count: commentCount,
      reviewer: reviewer,
      recommends: recommends,
      rating: rating,
      text: text,
      date_text: date,
      permalink: permalink,
      header: headerText.slice(0, 200),
      replies: replies
    };
  }

  // Facebook virtualizes the list: reviews far above the viewport are emptied again. Parse while scrolling and keep
  // every review seen in window.__fbxAcc (keyed by permalink), so nothing is lost.
  function keyOf(r) { return r.permalink || ((r.reviewer || '') + '|' + (r.text || '').slice(0, 80)); }
  function accumulate(opts) {
    window.__fbxRevOpts = opts || window.__fbxRevOpts || {};
    var acc = window.__fbxAcc || (window.__fbxAcc = { order: [], map: {} });
    var ps = F.posts();
    for (var i = 0; i < ps.length; i++) addReview(ps[i], opts, acc);
    return acc;
  }
  // one review read right after its date was hovered (new layout): Facebook empties it soon after it scrolls away
  function accumulateReview(P) {
    return addReview(P, window.__fbxRevOpts || {}, window.__fbxAcc || (window.__fbxAcc = { order: [], map: {} }));
  }
  function addReview(P, opts, acc) {
    if (!txt(P)) return acc;
    if (isNewReview(P) && !P.hasAttribute('data-fbx-stamped')) return acc;   // hover first (stampTarget)
    var r;
    try { r = F.parsePost(P, opts); } catch (e) { return acc; }
    if (!r.text && !r.reviewer) return acc;
    var k = F.keyOf(r), old = acc.map[k];
    if (!old) { acc.order.push(k); acc.map[k] = r; return acc; }
    // keep the richer replies: more of them, or the same ones with longer (expanded) text
    var tl = function (rs) { return (rs || []).reduce(function (n, c) { return n + (c.text || '').length; }, 0); };
    if ((r.replies || []).length > (old.replies || []).length ||
        ((r.replies || []).length === (old.replies || []).length && tl(r.replies) > tl(old.replies))) old.replies = r.replies;
    if (r.text && (!old.text || r.text.length > old.text.length)) old.text = r.text;
    if (old.comment_count == null && r.comment_count != null) old.comment_count = r.comment_count;
    if (old.reactions == null && r.reactions != null) old.reactions = r.reactions;
    if (!old.date_full && r.date_full) old.date_full = r.date_full;
    if ((r.tags || []).length > (old.tags || []).length) old.tags = r.tags;
    if ((r.photos || 0) > (old.photos || 0)) old.photos = r.photos;
    return acc;
  }

  // Loads the list gradually. Facebook can be slow: keep going until the count reaches
  // min(maxReviews, the page's own "(N reviews)" total), or nothing new arrived for a real wait (patience steps AND
  // minWaitMs since the last new review), with a nudge (up a little, then down to the end) before giving up.
  // opts: steps (per call), delayMs (default 900), maxReviews, patience (stable steps, default 7), minWaitMs (default 12000).
  // Timing: Facebook makes one request per batch of reviews however fast we scroll, so shorter waits mostly cut idle
  // time, not add requests; placeholders still get a double wait so nothing is skipped.
  async function scroll(opts) {
    opts = opts || {};
    var steps = opts.steps || 12, delay = opts.delayMs || 900, max = opts.maxReviews || 100000;
    var patience = opts.patience || 7, minWait = opts.minWaitMs == null ? 12000 : opts.minWaitMs;
    var st = window.__fbxState || (window.__fbxState = { last: 0, stable: 0, lastNewAt: Date.now(), nudges: 0 });
    var total = F.reviewTotal();
    var want = total ? Math.min(max, total) : max;
    var expanded = 0, c = 0, reason = null;
    var ps0 = F.posts(), freshLayout = ps0.length && isNewReview(ps0[0]);
    if (freshLayout) steps = 1;   // the helpers read each review's date (hover) between screens
    for (var i = 0; i < steps; i++) {
      // Expand "Вижте повече" on what is in view now and read it BEFORE scrolling on: Facebook empties reviews
      // that leave the viewport, so an expansion read one step later is lost.
      if (F.clickExpanders()) { await sleep(700); F.accumulate(opts); }
      // Facebook fills placeholders only when they enter the viewport: walk down gradually, not straight to the end.
      var ps = F.posts();
      var firstEmpty = ps.filter(function (p) { return !txt(p); })[0];
      // new layout: never jump past a review whose date is not read yet (the helpers hover it before the next call)
      var unread = freshLayout ? ps.filter(function (p) { return txt(p) && !p.hasAttribute('data-fbx-stamped'); })[0] : null;
      var target = firstEmpty || unread || ps[ps.length - 1];
      if (target) target.scrollIntoView({ block: 'center' });
      window.scrollBy(0, Math.round(window.innerHeight * 0.8));
      await sleep(firstEmpty ? delay * 2 : delay);   // a placeholder is still loading: give it time
      var clicked = F.clickExpanders();
      expanded += clicked;
      await sleep(clicked ? 600 : 150);   // let "Вижте повече" expand before reading
      c = F.accumulate(opts).order.length;
      if (c !== st.last) { st.stable = 0; st.last = c; st.lastNewAt = Date.now(); st.nudges = 0; }
      else st.stable += firstEmpty ? 0.5 : 1;
      if (c >= want) { reason = total && want === total ? 'reached_total' : 'reached_max'; break; }
      // Nothing new for a while: nudge (up a little, then to the very end) to make Facebook load the next batch.
      if (st.stable >= Math.ceil(patience / 2) && st.nudges < 3 && st.stable >= (st.nudges + 1) * Math.ceil(patience / 3)) {
        st.nudges++;
        window.scrollBy(0, -Math.round(window.innerHeight * 1.5));
        await sleep(delay);
        window.scrollTo(0, document.documentElement.scrollHeight);
        await sleep(delay * 2);
        c = F.accumulate(opts).order.length;
        if (c !== st.last) { st.stable = 0; st.last = c; st.lastNewAt = Date.now(); st.nudges = 0; }
      }
      if (st.stable >= patience && Date.now() - st.lastNewAt >= minWait) { reason = 'no_more'; break; }
    }
    c = F.accumulate(opts).order.length;
    if (!reason && c >= want) reason = total && want === total ? 'reached_total' : 'reached_max';
    return { count: c, target: want, review_total: total, expanded: expanded, done: !!reason, reason: reason,
             stable: st.stable, nudges: st.nudges, waited_ms: Date.now() - st.lastNewAt,
             visible: document.visibilityState };
  }

  // Second, slow pass over the already loaded list (no new page loads): Facebook renders the Page's reply previews
  // under reviews with a delay and empties reviews that leave the viewport, so one pass misses some. Walk from the
  // top to the end, expanding "Вижте повече" and reading at every step; the accumulator keeps the richest version.
  async function sweep(opts) {
    // Runs in short chunks (each js() call must return within ~25 s): call it again until `done`. It stops once the
    // last review has been passed — not at the very end of the page, which Facebook keeps extending.
    opts = opts || {};
    var delay = opts.sweepDelayMs || 700, budget = opts.chunkMs || 12000, t0 = Date.now();
    var st = window.__fbxSweep;
    if (!st || opts.restart) {
      st = window.__fbxSweep = { started: Date.now(), hits: 0 };
      window.scrollTo(0, 0);
      await sleep(delay);
    }
    var done = false, reason = null;
    while (Date.now() - t0 < budget) {
      if (F.clickExpanders()) await sleep(delay);
      F.accumulate(opts);
      await sleep(300);                        // previews that render late
      F.accumulate(opts);
      var ps = F.posts(), last = ps[ps.length - 1];
      var pastLast = !last || last.getBoundingClientRect().bottom < window.innerHeight * 0.4;
      var atEnd = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 80;
      if (pastLast || atEnd) {
        if (++st.hits >= 2) { done = true; reason = pastLast ? 'past_last_review' : 'page_end'; break; }
      } else st.hits = 0;
      if (opts.maxMs && Date.now() - st.started > opts.maxMs) { done = true; reason = 'time_limit'; break; }
      window.scrollBy(0, Math.round(window.innerHeight * 0.75));
      await sleep(delay);
    }
    var acc = F.accumulate(opts);
    var withReplies = acc.order.filter(function (k) { return (acc.map[k].replies || []).length; }).length;
    return { done: done, reason: reason, reviews: acc.order.length, with_replies: withReplies, ms: Date.now() - st.started };
  }

  // Is the second pass worth it? Only reviews with comments can get a (late) Page reply preview, and only a
  // truncated reply can still get longer. None of those: the second pass would find nothing new.
  function needsSweep(opts) {
    var acc = F.accumulate(opts || {}), n = 0;
    acc.order.forEach(function (k) {
      var r = acc.map[k], reps = r.replies || [];
      if ((r.comment_count || 0) > 0 || reps.some(function (x) { return x.truncated; })) n++;
    });
    return { need: n, reviews: acc.order.length };
  }

  async function extract(opts) {
    opts = opts || {};
    for (var k = 0; k < 4; k++) { if (!F.clickExpanders()) break; await sleep(700); }
    var ps = F.posts();
    var acc = F.accumulate(opts);
    var max = opts.maxReviews || acc.order.length;
    var out = acc.order.slice(0, max).map(function (k) { return acc.map[k]; });
    var body = txt(document.body).slice(0, 3000);
    return {
      reviews: out,
      diagnostics: {
        url: location.href.slice(0, 300),
        title: document.title,
        posts_found: ps.length,
        visibility: document.visibilityState,
        reviews_with_unloaded_comments: out.filter(function (r) { return (r.comment_count || 0) > r.replies.length; }).length,
        reviews_extracted: out.length,
        replies_extracted: out.reduce(function (s, r) { return s + r.replies.length; }, 0),
        login_wall: !!document.querySelector('form[action*="login"], input[name="pass"]'),
        checkpoint_or_captcha: /\/checkpoint|captcha/i.test(location.pathname + location.search) ||
          /security check|проверка за сигурност|captcha/i.test(body.slice(0, 600)),
        tab_state: F.tabState(out.length),
        review_total: F.reviewTotal(),
        recommend_pct: F.recommendPct(),
        sample_headers: out.slice(0, 3).map(function (r) { return r.header; }),
        override: F.override,
        override_error: F.overrideError || null
      }
    };
  }

  // On a single review's own page (its permalink), or with the post open in a dialog: the replies of that one post.
  async function extractPost(opts) {
    opts = opts || {};
    for (var k = 0; k < 6; k++) {
      window.scrollTo(0, document.documentElement.scrollHeight);
      await sleep(opts.delayMs || 1200);
      if (!F.clickExpanders() && k > 1) break;
    }
    var root = document.querySelector('[role="dialog"] [role="article"]') ? document.querySelector('[role="dialog"]') : document;
    var arts = Array.prototype.slice.call(root.querySelectorAll('[role="article"]'));
    var top = arts.filter(function (a) { return !F.isCommentEl(a) && !(a.parentElement && a.parentElement.closest('[role="article"]')); })[0];
    var P = top || (arts.length ? arts[0].parentElement : null);
    if (!P) return { review: null, diagnostics: { url: location.href.slice(0, 300), articles: arts.length } };
    // comments may sit beside the post article, not inside it: widen to the common container
    if (top && !top.querySelector('[role="article"]')) {
      var box = top.parentElement;
      while (box && box !== document.body && !Array.prototype.some.call(box.querySelectorAll('[role="article"]'), F.isCommentEl)) box = box.parentElement;
      if (box && box !== document.body) P = box;
    }
    var r = F.parsePost(P, opts);
    return { review: r, diagnostics: { url: location.href.slice(0, 300), articles: arts.length, replies: r.replies.length } };
  }

  // What kind of page this is right now: ok | login_required | blocked | not_found.
  function pageState() {
    var path = location.pathname, body = txt(document.body).slice(0, 4000);
    if (/^\/login/.test(path) || document.querySelector('form#login_form, form[action*="/login"] input[name="pass"]'))
      return { state: 'login_required', url: location.href };
    if (/^\/checkpoint/.test(path) || document.querySelector('iframe[src*="captcha"], iframe[title*="captcha" i]') ||
        /(security check|проверка за сигурност|confirm (that )?you'?re (a )?human|потвърдете, че сте човек|temporarily blocked|временно блокиран|you'?re temporarily blocked)/i.test(body))
      return { state: 'blocked', url: location.href };
    if (/(this content isn'?t available|това съдържание (в момента )?не е налично|page not found|страницата не е намерена|this page isn'?t available|тази страница не е налична|връзката може да е повредена)/i.test(body))
      return { state: 'not_found', url: location.href };
    return { state: 'ok', url: location.href };
  }

  // Search results (/search/pages or /search/places): one entry per result Page.
  function searchResults() {
    var main = document.querySelector('[role="main"]') || document.body;
    var out = [], seen = new Set();
    var links = main.querySelectorAll('a[href*="facebook.com/"], a[href^="/"]');
    for (var i = 0; i < links.length; i++) {
      var a = links[i], name = txt(a).split('\n')[0];
      var href = a.href.split('?')[0].replace(/\/$/, '');
      if (/profile\.php/.test(a.href)) href = a.href.replace(/&.*$/, '');
      if (!name || name.length > 120 || seen.has(href) || /\/(search|groups|events|hashtag|watch)\//.test(href)) continue;
      var box = a, k = 0;
      while (box.parentElement && k < 8) {
        var up = box.parentElement;
        var hrefs = new Set(Array.prototype.map.call(up.querySelectorAll('a[href]'), function (x) { return x.href.split('?')[0]; }));
        if (hrefs.size > 3) break;
        box = up; k++;
      }
      seen.add(href);
      out.push({ name: name, href: href, snippet: txt(box).replace(name, '').trim().slice(0, 400) });
    }
    return out;
  }

  function tabState(diagCount) {
    var body = txt(document.body);
    if (/(все още няма (оценка|отзиви)|no reviews yet|няма отзиви|\(0 (отзива|reviews)\))/i.test(body)) return 'no_reviews';
    // "No reviews" on its own line + "Be the first to leave one." (English UI, 2026): no reviews, unless a
    // "% recommend" is shown, which means there are some and the list did not load
    if ((/(?:^|\n)\s*no reviews\s*(?:\n|$)/i.test(body) || /be the first to (leave one|review|recommend)/i.test(body))
        && !/(\d+% (препоръка|recommend))/i.test(body) && !diagCount) return 'no_reviews';
    if (!/(reviews|отзиви|sk=reviews)/i.test(location.href)) return 'reviews_disabled';
    if (/(\d+% (препоръка|recommend))/i.test(body) && !diagCount) return 'unknown';
    return diagCount ? 'ok' : 'unknown';
  }

  function reviewTotal() {
    var body = txt(document.querySelector('[role="main"]') || document.body);
    var m = body.match(/\((\d[\d\s.,]*)\s*(отзив|review)/i)                       // "80% препоръка (8 отзива)"
         || body.match(/(?:^|\n)\s*(\d[\d\s.,]*)\s*(отзив|отзива|reviews?)\s*(?:\n|$)/i);  // "1 отзив" on its own line
    if (m) return parseInt(m[1].replace(/[^\d]/g, ''), 10);
    if (/(?:^|\n)\s*(няма отзиви|no reviews( yet)?)\s*(?:\n|$)/i.test(body)) return 0;
    return null;
  }

  function recommendPct() {
    var m = txt(document.querySelector('[role="main"]') || document.body)
      .match(/(\d{1,3})\s*%\s*(препоръка|recommend|recomienda|recommandent|empfehlen|consigliano|recomenda|poleca|recomandă)/i);
    return m ? parseInt(m[1], 10) : null;
  }

  F.re = { EXPAND: EXPAND, COMMENT_LABEL: COMMENT_LABEL, NEG: NEG, POS: POS, UI_NOISE: UI_NOISE,
           COMMENT_COUNT: COMMENT_COUNT, POST_LINK: POST_LINK, REPLY_LABEL: REPLY_LABEL, TIME_TXT: TIME_TXT };
  F.sel = {
    unit: '[aria-posinset]',                          // one review in the list (feed unit)
    article: '[role="article"]',                      // fallback review container / comment
    message: '[data-ad-rendering-role="story_message"], [data-ad-preview="message"], [data-ad-comet-preview="message"]',
    textBlock: 'div[dir="auto"], span[dir="auto"]'    // text paragraphs
  };
  F.txt = txt; F.sleep = sleep;
  F.clickExpanders = clickExpanders; F.isCommentEl = isCommentEl; F.posts = posts; F.commentSet = commentSet;
  F.ownerComment = ownerComment; F.cleanUrl = cleanUrl; F.textBlocks = textBlocks; F.labelAuthor = labelAuthor;
  F.parseComment = parseComment; F.parsePost = parsePost; F.keyOf = keyOf; F.accumulate = accumulate;
  // ---- logged-out ("lite") mode -------------------------------------------------------------------------------
  // Public data of a Page as Facebook shows it WITHOUT login: name, category, address, phone, website, followers,
  // "% recommend (N reviews)" and the first visible review. Reads the DOM only (the login / cookie dialogs stay up).
  function pageSummary() {
    // Works for the logged-out view (EN/BG) and the logged-in one; reads the Page's main column, never dialogs
    // (the notifications panel has its own <h1>).
    var main = document.querySelector('[role="main"]') || document.body;
    var dialogLines = new Set();
    Array.prototype.forEach.call(document.querySelectorAll('[role="dialog"]'), function (d) {
      txt(d).split('\n').forEach(function (l) { if (l.trim()) dialogLines.add(l.trim()); });
    });
    var clean = function (t) {
      return t.split('\n').map(function (l) { return l.trim(); })
        .filter(function (l) { return l && !dialogLines.has(l) && !/^[{\[]|"require"/.test(l); });
    };
    // logged-out pages keep the Page header outside [role=main]: use the whole page when main lacks it
    var lines = clean(txt(main));
    if (!lines.some(function (l) { return /%|·|последовател|followers/i.test(l); })) { main = document.body; lines = clean(txt(document.body)); }
    var body = lines.join('\n');
    var LABEL = /^(log in|forgot account\?|влизане|забравен профил\?|въведение|още|more|всички|all|информация|about|последователи|followers|снимки|photos|споменавания|mentions|публикации|posts|видеоклипове|videos|reels|събития|events|следване|follow|търсене|search|обадете се сега|call now|съобщение|message|харесване|like|подробности|details|intro|представяне|връзки|links|препоръчани|featured|филтри|filters)$/i;
    var h1 = Array.prototype.filter.call(document.querySelectorAll('h1'), function (h) { return !h.closest('[role="dialog"]'); })[0];
    var name = h1 ? txt(h1).replace(/\s+/g, ' ').replace(/[\s✓✔]+$/, '').trim() : null;
    if (!name) name = lines.filter(function (l) { return !LABEL.test(l); })[0] || null;
    if (!name || /^(известия|notifications|facebook)$/i.test(name))
      name = document.title.replace(/^\(\d+\)\s*/, '').replace(/\s*\|\s*Facebook.*$/, '').trim() || null;
    var rec = body.match(/(\d{1,3})\s*%\s*(recommend|препоръка|recomienda|recommandent|empfehlen|consigliano|recomenda|poleca|recomandă|συνιστούν|tavsiye)[^(\n]*\((\d[\d\s.,]*)\s*([^)\n]*)\)/i);
    var followers = body.match(/([\d.,]+\s*(хил\.|млн\.|[KkMm])?)\s*(followers|последователи|seguidores|abonnés|follower)/i);
    var head = lines.slice(0, 20);
    var category = null, catIdx = -1;
    for (var i = 0; i < lines.length; i++) {
      var m = lines[i].match(/^(Page|Страница|Página|Seite|Pagina|Strona|Σελίδα|Sayfa)\s*·\s*(.+)$/i);
      if (m) { catIdx = i; category = m[2].trim(); break; }
    }
    var price = null;
    if (!category) {  // logged-in: "<description>" then "<category>" [" · $$"] then "Още" in the header
      var more = head.findIndex(function (l) { return /^(още|more)$/i.test(l); });
      for (var k = more - 1; k > 0 && k >= more - 4; k--) {
        var cand = head[k];
        var pm = cand.match(/^[·\s]*(\${1,4})\s*$/);
        if (pm) { price = pm[1]; continue; }
        if (!cand.replace(/[·\s]/g, '')) continue;
        if (cand.length < 50 && !/\d|%/.test(cand) && !LABEL.test(cand) && cand !== name) {
          var pr = cand.match(/·\s*(\${1,4})\s*$/); if (pr && !price) price = pr[1];
          category = cand.replace(/\s*·.*$/, ''); catIdx = k; }
        break;
      }
    }
    // new Page layout: "<intro lines>" "<category>" "<name again>" "Подробности" — and the intro often lists the
    // stores with their phones (chains with one Page): keep those pairs
    var nameAgain = name ? lines.findIndex(function (l, i) { return i > 0 && l.replace(/\s+/g, ' ').trim() === name; }) : -1;
    if (!category && nameAgain > 1) {
      var cc = lines[nameAgain - 1];
      if (cc.length < 50 && !/\d|%|@/.test(cc) && !LABEL.test(cc)) { var pr2 = cc.match(/·\s*(\${1,4})\s*$/); if (pr2 && !price) price = pr2[1]; category = cc.replace(/\s*·.*$/, ''); catIdx = nameAgain - 1; }
    }
    var phoneRx = /^[+0(][\d\s()\-]{6,}$/;
    var introLocs = [];
    for (var q = 1; q < Math.min(lines.length, nameAgain > 0 ? nameAgain : 40); q++) {
      if (phoneRx.test(lines[q]) && lines[q - 1] && !phoneRx.test(lines[q - 1]) && !LABEL.test(lines[q - 1]) && lines[q - 1].length < 120)
        introLocs.push({ address: lines[q - 1], phone: lines[q] });
    }
    var emailM = body.match(/[\w.+-]+@[\w-]+(\.[\w-]+)+/);
    var det = lines.findIndex(function (l) { return /^(подробности|details|intro|представяне|въведение)$/i.test(l); });
    // logged-out: "Intro/Въведение" → "Page · category" → address, phone, site;  logged-in: category in the header,
    // address etc. under "Подробности/Details" further down
    var from = catIdx >= 0 ? catIdx : 0;
    if (det >= 0 && (catIdx < 0 || det > catIdx)) from = det;
    var address = null, phone = null, website = null, hours = null;
    for (var j = from; j < Math.min(lines.length, from + 25); j++) {
      var l = lines[j];
      if (j > from + 1 && /^(препоръчани|featured|публикации|posts|филтри|filters|снимки|photos)$/i.test(l)) break;
      if (!phone && /^[+0(][\d\s()\-]{6,}$/.test(l)) { phone = l; continue; }
      if (!website && /^(https?:\/\/)?[a-z0-9\-]+(\.[a-z0-9\-]+)+(\/\S*)?$/i.test(l) && !/facebook\.com/i.test(l)) { website = l; continue; }
      if (!hours && /^(open now|closed now|отворено|затворено|always open|винаги отворено|opens|отваря|temporarily closed|временно затворено)/i.test(l)) { hours = l; continue; }
      if (!address && /,/.test(l) && !/%|followers|последовател|\(/i.test(l) && l.length < 160 && !/[.!?]$/.test(l)
          && !/^(понеделник|вторник|сряда|четвъртък|петък|събота|неделя|monday|tuesday|wednesday|thursday|friday|saturday|sunday),|\d{4}\s*г\.\s*в\s*\d{1,2}:\d{2}|\b\d{4}\s+at\s+\d{1,2}:\d{2}/i.test(l)) {
        address = l.replace(/,\s*,/g, ',');
      }
    }
    var first = null;
    var art = main.querySelector('[role="article"]');
    if (art && (F.re.POS.test(txt(art).slice(0, 200)) || F.re.NEG.test(txt(art).slice(0, 200)))) {   // a review, not a post
      var t = txt(art);
      first = { header: (t.split('\n')[0] || '').slice(0, 200), recommends: F.re.NEG.test(t.slice(0, 300)) ? false : (F.re.POS.test(t.slice(0, 300)) ? true : null), text: t.slice(0, 600) };
    }
    if (!phone) { var ph = lines.slice(0, 40).filter(function (l) { return phoneRx.test(l); })[0]; if (ph) phone = ph; }
    // profile+: likes, blue badge, "typically replies within …", links to the brand's other networks
    var likes = body.match(/([\d.,]+\s*(хил\.|млн\.|[KkMm])?)\s*(харесвания|харесване|likes|like)(?![a-zа-я])/i);
    var badge = false;
    if (h1) {
      var hb = h1.parentElement || h1;
      badge = !!(h1.querySelector('[aria-label*="erified" i], [aria-label*="отвърден" i], [title*="erified" i]') ||
                 hb.querySelector('[aria-label*="erified" i], [aria-label*="отвърден" i]'));
    }
    var resp = body.match(/(обикновено отговаря[^\n]{0,40}|отговаря много бързо[^\n]{0,30}|много отзивчив[^\n]{0,40}|typically (replies|responds)[^\n]{0,40}|very responsive[^\n]{0,40})/i);
    var socials = [], seenS = {};
    Array.prototype.forEach.call(main.querySelectorAll('a[href]'), function (a) {
      var h = a.href;
      try { var u = new URL(h); if (/l\.facebook\.com$/.test(u.hostname) && u.searchParams.get('u')) h = u.searchParams.get('u'); } catch (e) { return; }
      var m = h.match(/^https?:\/\/(www\.)?(instagram\.com|tiktok\.com|youtube\.com|youtu\.be|x\.com|twitter\.com|linkedin\.com|pinterest\.[a-z]+)\/[^?#\s]*/i);
      if (m && !seenS[m[0].toLowerCase()]) { seenS[m[0].toLowerCase()] = 1; socials.push(m[0]); }
    });
    var ig = socials.filter(function (s) { return /instagram\.com/i.test(s); })[0] || null;
    if (!ig) { var igt = body.match(/(?:^|\n)(?:instagram[:\s]*)?@?([a-z0-9_.]{3,30})\n?instagram/i); if (igt) ig = 'https://www.instagram.com/' + igt[1]; }
    return {
      url: location.href.split('?')[0], name: name, category: category, address: address, phone: phone,
      website: website, hours: hours, followers: followers ? followers[1].trim() : null,
      intro_locations: introLocs.slice(0, 50),
      likes: likes ? likes[1].trim() : null, verified: badge || null, response_badge: resp ? resp[1].trim() : null,
      instagram: ig, socials: socials.slice(0, 8),
      price: price, email: emailM ? emailM[0] : null,
      recommend_pct: rec ? parseInt(rec[1], 10) : null,
      review_total: rec ? parseInt(rec[3].replace(/[^\d]/g, ''), 10) : null,
      first_review: first, state: pageState().state,
      login_dialog: /see more (on|from)|вижте повече (във|от)|log in|влезте/i.test(Array.prototype.map.call(document.querySelectorAll('[role="dialog"]'), function (d) { return txt(d); }).join(' '))
    };
  }

  // The Page's "Page transparency" tab (<page>/about_profile_transparency): creation date, name changes, whether it
  // runs ads, where the people who manage it are. Facebook shows "value" above or below its label; both are read.
  function transparency() {
    var main = document.querySelector('[role="main"]') || document.body;
    var lines = txt(main).split('\n').map(function (l) { return l.trim(); }).filter(Boolean);
    var year = /(19|20)\d{2}/;
    var near = function (i) {
      for (var d = 1; d <= 2; d++) {
        if (lines[i + d] && year.test(lines[i + d]) && lines[i + d].length < 60) return lines[i + d];
        if (lines[i - d] && year.test(lines[i - d]) && lines[i - d].length < 60) return lines[i - d];
      }
      return null;
    };
    var created = null, names = [], ads = null, admins = null, found = false;
    for (var i = 0; i < lines.length; i++) {
      var l = lines[i];
      if (/прозрачност на страницата|page transparency/i.test(l)) found = true;
      var inl = l.match(/^(дата на създаване|създадена на|page created|creation date|created)\s*[-–:·]?\s*(.*\d{4}.*)$/i);
      if (!created && inl) { created = inl[2].trim(); found = true; continue; }
      if (!created && /^(дата на създаване|създадена|страницата е създадена|page created|creation date|date created)(?![a-zа-я])/i.test(l)) { created = near(i); found = true; }
      if (/^(промени(те)? (в|на) името|предишни имена|смени на името|name changes|changed name|previous names)/i.test(l)) {
        found = true;
        for (var j = i + 1; j < Math.min(lines.length, i + 12); j++) {
          if (/^(дата на създаване|page created|реклами|ads|организации|organizations|основно местоположение|primary country)/i.test(lines[j])) break;
          if (lines[j].length < 120) names.push(lines[j]);
        }
      }
      if (ads === null && /(в момента (се )?рекламира|в момента пуска реклами|is currently running ads|this page is running ads)/i.test(l)) { ads = true; found = true; }
      if (ads === null && /(не (се )?рекламира в момента|в момента не пуска реклами|not currently running ads|isn't running ads|is not running ads)/i.test(l)) { ads = false; found = true; }
      if (!admins && /(основно местоположение|държава\/регион|primary country\/region|primary country location)/i.test(l)) {
        var nx = lines[i + 1] || ''; if (nx && nx.length < 120 && !/^(виж|see|научете|learn)/i.test(nx)) admins = nx; found = true;
      }
    }
    return { found: found, created: created, name_changes: names.slice(0, 10), ads_running: ads, admin_countries: admins,
             state: pageState().state };
  }

  // Results of a web search page (DuckDuckGo HTML or Bing) that point to facebook.com: [{title, url, snippet}].
  function webResults() {
    var out = [], seen = new Set();
    var links = document.querySelectorAll('a[href]');
    for (var i = 0; i < links.length; i++) {
      var a = links[i], href = a.href;
      try {
        var u = new URL(href);
        var target = u.searchParams.get('uddg') || u.searchParams.get('u') || href;   // DuckDuckGo / redirectors
        if (/^a1aHR0/.test(target)) { try { target = atob(target.slice(2).replace(/-/g, '+').replace(/_/g, '/')); } catch (e) {} }  // Bing
        if (!/^https?:\/\/([a-z\-]+\.)?facebook\.com\//i.test(target)) continue;
        if (seen.has(target)) continue;
        var box = a.closest('.result, .b_algo, li, article, div') || a.parentElement;
        var h = box && box.querySelector('h2, h3');
        var title = (h ? txt(h) : txt(a)).split('\n').filter(function (x) { return x && !/^https?:|^[a-z0-9.\-]+\.[a-z]{2,}$/i.test(x); })[0] || txt(a);
        if (!title) continue;
        seen.add(target);
        out.push({ title: title.slice(0, 200), url: target, snippet: txt(box).replace(title, '').trim().slice(0, 300) });
      } catch (e) { /* not a URL */ }
    }
    return out;
  }

  // ---- the Page's own posts, the comments under one post, its ads in the Ad Library ------------------------------
  var MONTH_RX = '(януари|февруари|март|април|май|юни|юли|август|септември|октомври|ноември|декември|january|february|march|april|may|june|july|august|september|october|november|december)';
  var POST_DATE = new RegExp('^((понеделник|вторник|сряда|четвъртък|петък|събота|неделя|monday|tuesday|wednesday|thursday|friday|saturday|sunday),?\\s+)?(\\d{1,2}\\s+' + MONTH_RX + '|' + MONTH_RX + '\\s+\\d{1,2})[^\\n]{0,40}\\d{4}', 'i');
  var num = function (s) {
    if (s == null) return null;
    var m = String(s).replace(/ /g, ' ').match(/([\d.,]+)\s*(хил\.|млн\.|[KkMm])?/);
    if (!m) return null;
    var v = parseFloat(m[1].replace(/\s/g, '').replace(',', '.'));
    if (/хил|k/i.test(m[2] || '')) v *= 1000; else if (/млн|m/i.test(m[2] || '')) v *= 1000000;
    return Math.round(v);
  };
  var cleanLink = function (h) { return (h || '').replace(/[?&]__cft__\[0\]=[^&]*/g, '').replace(/[?&]__tn__=[^&]*/g, '').replace(/\?$/, ''); };

  // top-level posts of the Page timeline (never the account's own news feed: only [role=main] of a Page)
  function pagePostEls() {
    var main = document.querySelector('[role="main"]');
    if (!main) return [];
    var arts = Array.prototype.filter.call(main.querySelectorAll('[role="article"]'), function (a) {
      return !(a.parentElement && a.parentElement.closest('[role="article"]')) && !F.isCommentEl(a);
    });
    // the new layout wins when present: its [role=article] boxes are comments (some not labelled as such)
    var fresh = newLayoutPostEls(main);
    return fresh.length ? fresh : arts;
  }

  // Dec 2026: Page timelines render posts without role=article (and without a feed); [role=article] is left only on
  // comments. A post is then the smallest box around its author line that also holds the post's own like button.
  function newLayoutPostEls(main) {
    var out = [];
    Array.prototype.forEach.call(main.querySelectorAll('[data-ad-rendering-role="profile_name"]'), function (n) {
      if (n.closest('[role="article"]')) return;
      var p = n.parentElement;
      while (p && p !== main && !p.querySelector('[data-ad-rendering-role="like_button"],[data-ad-rendering-role="comment_button"]')) p = p.parentElement;
      if (!p || p === main || out.indexOf(p) >= 0) return;
      // a name with no buttons of its own (the "Featured" header above the timeline) climbs to the box holding the
      // whole feed: a box with more than one post's buttons is not a post (it hid all 25 posts of Kaufland Bulgaria)
      if (p.querySelectorAll('[data-ad-rendering-role="like_button"]').length > 1 ||
          p.querySelectorAll('[data-ad-rendering-role="comment_button"]').length > 1) return;
      out.push(p);
    });
    return out.filter(function (p) { return !out.some(function (q) { return q !== p && q.contains(p); }); });
  }
  function isNewUnit(A) { return A.getAttribute('role') !== 'article'; }

  // In that layout the date is scrambled into single letters and the link stays empty until the mouse rests on the
  // timestamp: then Facebook shows the full date in a tooltip and fills in the post's link (what a person sees on
  // hover). The helpers move the mouse there (stampTarget -> mouse -> readStamp) before a post is collected.
  var STAMP_LINK = /\/posts\/|\/reel\/|\/videos\/|story_fbid=|\/permalink\/|\/photo|pfbid/;
  function stampAnchor(A) {
    var sm = A.querySelector('[data-ad-rendering-role="story_message"]');
    var as = A.querySelectorAll('a[href]');
    for (var i = 0; i < as.length; i++) {
      var a = as[i], h = a.getAttribute('href') || '';
      if (sm && (sm.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING)) break;   // only the header
      if (a.closest('[data-ad-rendering-role="profile_name"]') || /\/stories\//.test(h)) continue;
      if (/^\?__cft__/.test(h) || STAMP_LINK.test(h)) return a;
    }
    return null;
  }
  var stampSeq = 0;
  // posts already saved by an earlier pass over this Page (the browser dropped mid-way): recognised by their text,
  // they take the saved date and link without a hover, so a second pass scrolls quickly to where the first stopped
  var known = {};
  function knownKey(A) {
    var sm = A.querySelector('[data-ad-rendering-role="story_message"]');
    var t = sm ? txt(sm).replace(/\s+/g, ' ').trim().slice(0, 80) : '';
    return t.length >= 20 ? t : '';
  }
  function setKnown(list) {
    known = {};
    (list || []).forEach(function (x) { if (x && x.t && x.t.length >= 20) known[x.t.replace(/\s+/g, ' ').trim().slice(0, 80)] = x; });
    return Object.keys(known).length;
  }
  function stampTarget(kind) {
    var review = kind === 'review';
    var els = review ? F.posts() : pagePostEls();
    for (var i = 0; i < els.length; i++) {
      var A = els[i];
      if (!(review ? isNewReview(A) : isNewUnit(A)) || A.hasAttribute('data-fbx-stamped') || !nearView(A)) continue;
      if (review && !txt(A)) continue;   // a placeholder still loading
      var kn = !review && knownKey(A) && known[knownKey(A)];
      if (kn) {
        if (kn.d) A.setAttribute('data-fbx-date', kn.d);
        if (kn.h) A.setAttribute('data-fbx-href', kn.h);
        A.setAttribute('data-fbx-stamped', 'known');
        accumulateOne(A);
        continue;
      }
      var a = stampAnchor(A);
      if (!a) { A.setAttribute('data-fbx-stamped', 'none'); continue; }
      var id = 'p' + Date.now().toString(36) + '_' + (++stampSeq);   // always new: unique across re-injections
      A.setAttribute('data-fbx-id', id);
      A.setAttribute('data-fbx-kind', review ? 'review' : 'post');
      a.scrollIntoView({ block: 'center' });
      var r = a.getBoundingClientRect();
      return { id: id, x: r.left + Math.min(r.width / 2, 12), y: r.top + r.height / 2 };
    }
    return null;
  }
  function readStamp(id, last) {
    var A = document.querySelector('[data-fbx-id="' + id + '"]');
    if (!A) return { gone: true };
    var a = stampAnchor(A), href = a ? a.href : '';
    var tips = Array.prototype.map.call(document.querySelectorAll('[role="tooltip"]'), txt)
      .filter(function (t) { return POST_DATE.test(t); });
    var tip = tips[tips.length - 1] || '', link = STAMP_LINK.test(href) ? cleanLink(href) : '';
    var ok = !!(tip && link);
    if (ok || last) {
      if (tip) A.setAttribute('data-fbx-date', tip);
      if (link) A.setAttribute('data-fbx-href', link);
      A.setAttribute('data-fbx-stamped', ok ? 'ok' : 'partial');
      if (A.getAttribute('data-fbx-kind') === 'review') accumulateReview(A);
      else accumulateOne(A);   // collected at once: Facebook drops posts far above the screen before the next scroll
    }
    return { ok: ok, date: tip, link: link };
  }
  // the date tooltip now shown, if any (the helpers wait for it to close before the next post: never a stale date)
  function stampTip() {
    var tips = Array.prototype.map.call(document.querySelectorAll('[role="tooltip"]'), txt)
      .filter(function (t) { return POST_DATE.test(t); });
    return tips[tips.length - 1] || '';
  }

  function parsePagePost(A) {
    var t = txt(A); if (!t) return null;
    var fresh = isNewUnit(A);
    var lines = t.split('\n').map(function (l) { return l.trim(); }).filter(Boolean);
    var links = Array.prototype.map.call(A.querySelectorAll('a[href]'), function (a) { return a.href; });
    var perma = (fresh && A.getAttribute('data-fbx-href')) ||
                links.filter(function (h) { return /\/posts\/|story_fbid=|\/permalink\//.test(h) && !/comment_id=/.test(h); })[0] ||
                links.filter(function (h) { return /\/videos\/|\/reel\//.test(h); })[0] ||
                links.filter(function (h) { return /\/photo\/?\?fbid=|\/photos\//.test(h); })[0] || null;
    var labels = Array.prototype.map.call(A.querySelectorAll('[aria-label]'), function (x) { return x.getAttribute('aria-label') || ''; });
    var lab = function (rx) { for (var i = 0; i < labels.length; i++) { var m = labels[i].match(rx); if (m) return num(m[1]); } return null; };
    var dIdx = lines.findIndex(function (l) { return POST_DATE.test(l); });
    var date_full = (fresh && A.getAttribute('data-fbx-date')) || (dIdx >= 0 ? lines[dIdx] : null);
    // text: after the "·" that follows the date stamps, up to the counters
    var start = dIdx >= 0 ? dIdx + 1 : 1;
    var shortDate = new RegExp('^(\\d{1,2}\\s+' + MONTH_RX + '|' + MONTH_RX + '\\s+\\d{1,2})(\\s+(в|at)\\s+\\d{1,2}:\\d{2})?(\\s*г\\.)?$', 'i');
    while (start < lines.length && (/^(\d+\s*(мин|ч|д|сед|г|m|h|d|w|y)\.?|·|преди .+|just now|току-що|вчера.*|yesterday.*)$/i.test(lines[start]) || shortDate.test(lines[start]) || lines[start].length <= 2)) start++;
    var body = [];
    for (var j = start; j < lines.length; j++) {
      var l = lines[j];
      if (/^[\d.,]+\s*(хил\.|млн\.|[KkMm])?$/.test(l) || /^(харесване|коментар|споделяне|like|comment|share|всички реакции|all reactions|преглед на още коментари|view more comments|най-подходящи|most relevant|коментиране като|comment as)/i.test(l)) break;
      body.push(l);
    }
    var text = body.join('\n').replace(/\s*(\.\.\.|…)?\s*(вижте повече|see more)\s*$/i, '').replace(/\s*(вижте по-малко|see less)\s*$/i, '').trim();
    var head = lines.slice(0, Math.max(dIdx, 0) + 1).join(' ');
    if (fresh) {   // the text is the post's own message box; the header is the author line + the hovered date
      var sm = A.querySelector('[data-ad-rendering-role="story_message"]');
      text = sm ? txt(sm).replace(/\s*(\.\.\.|…)?\s*(вижте повече|see more)\s*$/i, '').replace(/\s*(вижте по-малко|see less)\s*$/i, '').trim() : '';
      head = ((txt(A.querySelector('[data-ad-rendering-role="profile_name"]')).split('\n')[0] || '') + ' ' + (date_full || '')).trim();
    }
    var photos = links.filter(function (h) { return /\/photo\/?\?fbid=|\/photos\//.test(h); }).length;
    var type = /\/reel\//.test(links.join(' ')) ? 'reel' : /\/videos\//.test(links.join(' ')) ? 'video' :
               photos > 1 ? 'album' : photos ? 'photo' :
               /събитие|event/i.test(head) ? 'event' : links.some(function (h) { return /l\.facebook\.com\/l\.php/.test(h); }) ? 'link' : 'text';
    var reactions = lab(/^(?:харесване|всички реакции|like|all reactions)[:\s]+([\d.,]+\s*(?:хил\.|млн\.|[KkMm])?)/i);
    if (reactions == null) { var rl = lines.filter(function (l) { return /^[\d.,]+\s*(хил\.|млн\.|[KkMm])?$/.test(l); })[0]; reactions = rl ? num(rl) : null; }
    var images = contentImages(A);
    if (fresh) {
      // the new layout has one label per reaction kind ("Like: 8 people", "Love: 1 person"): all of them together
      var sum = 0, kinds = 0;
      Array.prototype.forEach.call(A.querySelectorAll('[aria-label]'), function (e) {
        if (e.closest('[role="article"]')) return;   // a comment's reactions are not the post's
        var m = (e.getAttribute('aria-label') || '').match(/^[^\s:,]+:\s*([\d.,]+\s*(?:хил\.|млн\.|[KkMm])?)\s*(?:people|person|души|човек)/i);
        if (m) { sum += num(m[1]) || 0; kinds++; }
      });
      if (kinds) reactions = sum;
      // its photo links stay "?__cft__" until hovered: a post that shows photos is a photo / album post
      if (type === 'text' && images.length) type = images.length > 1 ? 'album' : 'photo';
      if ((type === 'photo' || type === 'album') && !photos) photos = images.length;
    }
    return {
      permalink: perma ? cleanLink(perma) : null, date_full: date_full, text: text, type: type, photos: photos,
      reactions: reactions,
      comments: lab(/,\s*([\d.,]+\s*(?:хил\.|млн\.|[KkMm])?)\s*(коментар|comment)/i) || 0,
      shares: lab(/,\s*([\d.,]+\s*(?:хил\.|млн\.|[KkMm])?)\s*(споделян|share)/i) || 0,
      views: num((t.match(/([\d.,]+\s*(хил\.|млн\.|[KkMm])?)\s*(гледания|показвания|views|plays)/i) || [])[0]),
      header: head.slice(0, 200),
      images: images
    };
  }

  // The content photos of one post / comment (never avatars, emoji or reaction icons): fbcdn images at least 120 px,
  // and only the element's own (a reply's photo belongs to the reply). The model describes them later.
  function contentImages(el) {
    var out = [];
    Array.prototype.forEach.call(el.querySelectorAll('img'), function (im) {
      var owner = im.closest('[role="article"]');
      if (owner !== el && !(owner === null && el.getAttribute('role') !== 'article')) return;
      var src = im.currentSrc || im.src || '';
      if (!/scontent|fbcdn/.test(src) || /\/rsrc\.php|emoji|static\.xx/.test(src)) return;
      var r = im.getBoundingClientRect();
      var w = Math.max(im.naturalWidth || 0, im.width || 0, r.width || 0), h = Math.max(im.naturalHeight || 0, im.height || 0, r.height || 0);
      if (w < 120 || h < 120) return;
      if (out.indexOf(src) < 0) out.push(src);
    });
    // a video / reel: its cover frame (the poster) is what the model describes
    Array.prototype.forEach.call(el.querySelectorAll('video[poster]'), function (v) {
      if (!v.getAttribute || !v.closest) return;
      var owner = v.closest('[role="article"]');
      if (owner !== el && !(owner === null && el.getAttribute('role') !== 'article')) return;
      var src = v.getAttribute('poster') || '';
      if (/scontent|fbcdn/.test(src) && out.indexOf(src) < 0) out.unshift(src);
    });
    return out.slice(0, 10);
  }

  function postKey(p) {
    var path = (p.permalink || '').replace(/^https?:\/\/[^/]+/, '');
    var id = (path.match(/pfbid\w+|story_fbid=\d+|\/(posts|videos|reel)\/\d+|fbid=\d+/) || [])[0];
    return id || ((p.date_full || '') + '|' + (p.text || '').slice(0, 40));
  }

  // only posts near the viewport: re-parsing hundreds of passed posts on every step made one call exceed the
  // ~25 s evaluate limit on big Pages
  function nearView(A) { var r = A.getBoundingClientRect(); return r.bottom > -2 * innerHeight && r.top < 3 * innerHeight; }

  function expandVisiblePosts() {
    var n = 0;
    pagePostEls().forEach(function (A) {
      if (!nearView(A)) return;
      Array.prototype.forEach.call(A.querySelectorAll('div[role="button"], span[role="button"]'), function (b) {
        var t = txt(b);
        if (t && t.length < 30 && /^(вижте повече|see more)$/i.test(t)) { try { b.click(); n++; } catch (e) {} }
      });
    });
    return n;
  }

  function accumulatePosts(all) {
    var acc = window.__fbxPosts || (window.__fbxPosts = { order: [], map: {} });
    pagePostEls().forEach(function (A) { if (all || nearView(A)) accumulateOne(A, acc); });
    return acc;
  }

  function accumulateOne(A, acc) {
    acc = acc || window.__fbxPosts || (window.__fbxPosts = { order: [], map: {} });
    if (isNewUnit(A) && !A.hasAttribute('data-fbx-stamped')) return acc;   // its date / link are read first (hover)
    (function () {
      var p; try { p = parsePagePost(A); } catch (e) { return; }
      if (!p || (!p.text && !p.permalink && !p.date_full)) return;
      var k = postKey(p), old = acc.map[k];
      if (!old) { acc.order.push(k); acc.map[k] = p; return; }
      if ((p.text || '').length > (old.text || '').length) old.text = p.text;
      if (!old.date_full && p.date_full) old.date_full = p.date_full;
      if (!old.permalink && p.permalink) old.permalink = p.permalink;
      ['reactions', 'comments', 'shares', 'views'].forEach(function (f) { if ((p[f] || 0) > (old[f] || 0)) old[f] = p[f]; });
      (p.images || []).forEach(function (u) { old.images = old.images || []; if (old.images.indexOf(u) < 0 && old.images.length < 10) old.images.push(u); });
    })();
    return acc;
  }

  // Videos and reels scrolled far past keep their buffers: after ~20 min of a reel-heavy brand Page the tab ran out
  // of memory and the browser connection dropped (Kaufland Bulgaria at 372 posts). Only this page's own players.
  function freeVideos() {
    Array.prototype.forEach.call(document.querySelectorAll('video'), function (v) {
      try {
        var r = v.getBoundingClientRect();
        if (r.bottom > -2 * window.innerHeight) return;
        v.pause();
        if (v.getAttribute('src')) { v.removeAttribute('src'); v.load(); }
      } catch (e) { /* a player Facebook already tore down */ }
    });
  }

  // The Page's own "Filters" -> "Go to: year / month" (ending date): the feed then starts at the end of that month.
  // A big Page is read in parts this way: one long scroll holds every post in memory (Facebook's new layout never
  // drops them) and the tab dies after ~350 posts. Only opens the dialog and picks; nothing is written.
  async function goToMonth(year, month) {
    var w = function (ms) { return sleep(ms); };
    var lab = function (e) { return ((e.getAttribute('aria-label') || e.innerText || '') + '').trim(); };
    var btn = Array.prototype.filter.call(document.querySelectorAll('[role="button"]'), function (e) {
      return /^(filters|филтри)$/i.test(lab(e)); })[0];
    if (!btn) return { ok: false, reason: 'no_filters' };
    btn.scrollIntoView({ block: 'center' }); await w(700); btn.click(); await w(2000);
    var dlg = function () { return Array.prototype.filter.call(document.querySelectorAll('[role="dialog"]'), function (d) {
      return /go to|отиди|post filters|филтри за публикации/i.test(d.innerText || ''); }).pop(); };
    var d = dlg(); if (!d) return { ok: false, reason: 'no_dialog' };
    var pick = async function (idx, want) {
      var cs = d.querySelectorAll('[role="combobox"],[aria-haspopup]'); if (!cs[idx]) return false;
      cs[idx].click(); await w(1000);
      var items = Array.prototype.filter.call(document.querySelectorAll('[role="option"],[role="menuitemradio"],[role="menuitem"]'),
        function (o) { return (o.innerText || '').trim(); });
      var it = typeof want === 'string' ? items.filter(function (o) { return o.innerText.trim() === want; })[0] : items[want];
      if (!it) { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); return false; }
      it.click(); await w(1000); d = dlg() || d; return true;
    };
    if (!(await pick(0, String(year)))) return { ok: false, reason: 'no_year' };
    if (!(await pick(1, month))) return { ok: false, reason: 'no_month' };   // [placeholder, January … December]
    var done = Array.prototype.filter.call(d.querySelectorAll('[role="button"]'), function (b) { return /^(done|готово)$/i.test(lab(b)); })[0];
    if (!done) return { ok: false, reason: 'no_done' };
    done.click(); await w(4000);
    window.__fbxPostState = null; window.scrollTo(0, 0);
    return { ok: true };
  }

  // Scroll the Page timeline, collecting posts as they pass (Facebook empties posts far above the viewport).
  // opts: steps, delayMs, maxPosts, since ('YYYY-MM-DD': stop once posts are older)
  async function scrollPosts(opts) {
    opts = opts || {};
    var steps = opts.steps || 8, delay = opts.delayMs || 1100, max = opts.maxPosts || 100000;
    var budget = opts.budgetMs || 8000, t0 = Date.now();   // always return well inside the evaluate limit
    var st = window.__fbxPostState || (window.__fbxPostState = { last: 0, stable: 0, lastNewAt: Date.now() });
    var reason = null, acc;
    var els0 = pagePostEls(), fresh = els0.length && isNewUnit(els0[0]);
    if (fresh) steps = 1;   // new layout: one screen at a time, so the helpers can read every post's date first
    for (var i = 0; i < steps && Date.now() - t0 < budget; i++) {
      if (expandVisiblePosts()) await sleep(600);
      freeVideos();
      acc = accumulatePosts();
      var els = pagePostEls(), lastEl = els[els.length - 1];
      if (fresh) lastEl = els.filter(function (A) { return !A.hasAttribute('data-fbx-stamped'); })[0] || lastEl;
      if (lastEl) lastEl.scrollIntoView({ block: 'center' });
      window.scrollBy(0, Math.round(window.innerHeight * 0.85));
      await sleep(delay);
      acc = accumulatePosts();
      var c = acc.order.length;
      if (c !== st.last) { st.last = c; st.stable = 0; st.lastNewAt = Date.now(); } else st.stable++;
      if (c >= max) { reason = 'reached_max'; break; }
      if (opts.since) {
        var oldest = acc.order.map(function (k) { return acc.map[k].date_full; }).filter(Boolean).slice(-1)[0];
        if (oldest && F.dateIso && F.dateIso(oldest) && F.dateIso(oldest) < opts.since) { reason = 'reached_since'; break; }
      }
      if (Date.now() - t0 > budget) break;   // a throttled background tab: hand back what we have, the caller loops
      if (st.stable >= 6 && Date.now() - st.lastNewAt > 12000) {
        window.scrollTo(0, document.documentElement.scrollHeight); await sleep(delay * 2);
        if (accumulatePosts().order.length === c) {
          // Facebook throttling the account: the feed stays on grey placeholders under a spinner with this note
          // (seen from 19:43 after a long day: every Page stopped at its first post). Not the end of the timeline.
          var stuck = /taking longer than expected|отнема повече време от очакваното/i.test(document.body.innerText || '');
          reason = stuck ? 'throttled' : 'no_more'; break;
        }
      }
    }
    acc = accumulatePosts();
    return { count: acc.order.length, done: !!reason, reason: reason, stable: st.stable };
  }

  function collectedPosts() { var acc = window.__fbxPosts || accumulatePosts(); return acc.order.map(function (k) { return acc.map[k]; }); }

  function dateIso(s) {
    var m = String(s || '').toLowerCase().match(new RegExp('(\\d{1,2})\\s+' + MONTH_RX + '\\s*,?\\s*(\\d{4})?'));
    var months = ['януари','февруари','март','април','май','юни','юли','август','септември','октомври','ноември','декември'];
    var en = ['january','february','march','april','may','june','july','august','september','october','november','december'];
    if (m) { var mi = months.indexOf(m[2]); if (mi < 0) mi = en.indexOf(m[2]); var y = m[3] || new Date().getFullYear();
      return y + '-' + String(mi + 1).padStart(2, '0') + '-' + String(m[1]).padStart(2, '0'); }
    var e = String(s || '').toLowerCase().match(new RegExp(MONTH_RX + '\\s+(\\d{1,2}),?\\s*(\\d{4})'));   // "December 9, 2026"
    if (e) { var ei = en.indexOf(e[1]);
      if (ei >= 0) return e[3] + '-' + String(ei + 1).padStart(2, '0') + '-' + String(e[2]).padStart(2, '0'); }
    return null;
  }

  // The comments of the open post (permalink → Facebook shows it in a dialog over the feed: read ONLY that dialog).
  var COMMENT_LABEL = /^(коментар|отговор|comment|reply)\s+(от|by)\s/i;
  function hasComments(el) {
    return !!el && Array.prototype.some.call(el.querySelectorAll('[role="article"][aria-label]'), function (a) {
      return COMMENT_LABEL.test(a.getAttribute('aria-label') || '');
    });
  }

  function postDialog() {
    // a post dialog, never the notifications panel (its items are articles too, but not "Коментар от …")
    var ds = Array.prototype.filter.call(document.querySelectorAll('[role="dialog"]'), function (d) {
      return hasComments(d) || /^(публикацията на|post by|.+'s post)/i.test(txt(d).slice(0, 80));
    });
    return ds[ds.length - 1] || null;
  }

  // where the comments of the open post are: its dialog, the page, or the side panel of the photo viewer / reel
  // (role=complementary) — album photos and videos (which open as reels) keep them there
  function commentRoot() {
    var d = postDialog();
    if (d) return d;
    var main = document.querySelector('[role="main"]');
    var cands = [main].concat(Array.prototype.slice.call(document.querySelectorAll('[role="complementary"]')));
    for (var i = 0; i < cands.length; i++) if (hasComments(cands[i])) return cands[i];
    return main;
  }

  // a reel / video shows its comments only after its "Коментар, N коментара" button (opens the panel; writes nothing)
  async function openCommentsPanel() {
    if (hasComments(commentRoot())) return false;
    var b = Array.prototype.find.call(document.querySelectorAll('[aria-label]'), function (e) {
      return /^(коментар|comment),\s*[\d.,]+/i.test(e.getAttribute('aria-label') || '');
    });
    if (!b) return false;
    try { b.click(); } catch (e) { return false; }
    await sleep(2500);
    return true;
  }

  async function expandComments(opts) {
    opts = opts || {};
    var panel = await F.openCommentsPanel();
    var root = F.commentRoot();
    if (!root) return { clicked: 0, panel: panel };
    var clicked = 0, rounds = opts.rounds || 6;
    for (var r = 0; r < rounds; r++) {
      var n = 0;
      Array.prototype.forEach.call(root.querySelectorAll('div[role="button"], span[role="button"]'), function (b) {
        var t = txt(b);
        if (t && t.length < 60 && /^(вижте още коментари|преглед на още коментари|view more comments|вижте всички \d+ отговора|вижте \d+ отговор|преглед на \d+ отговор|view \d+ repl|view all \d+ repl|\d+ отговора|\d+ replies|вижте повече|see more)/i.test(t)) {
          try { b.click(); n++; } catch (e) {}
        }
      });
      clicked += n;
      if (!n) break;
      await sleep(opts.delayMs || 1200);
    }
    return { clicked: clicked, panel: panel };
  }

  function postComments(pageName) {
    var root = F.commentRoot();
    if (!root) return { found: false, comments: [] };
    var out = [], seen = {};
    Array.prototype.forEach.call(root.querySelectorAll('[role="article"][aria-label]'), function (a) {
      var label = a.getAttribute('aria-label') || '';
      var m = label.match(/^(коментар|отговор|comment|reply)\s+(от|by)\s+(.+?)\s+((преди|before|\d).*|току-що|just now)?$/i);
      if (!m) return;
      var author = m[3].trim(), when = (m[4] || '').trim(), replyTo = null;
      var rt = author.match(/\s+(?:на коментара на|на отговора на|в отговор на)\s+(.+)$|\s+to\s+(.+?)['’]s\s+(?:comment|reply)\b.*$/i);
      if (rt) { replyTo = (rt[1] || rt[2] || '').trim(); author = author.slice(0, rt.index).trim(); }
      var normName = function (s) { return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase(); };
      var isPage = (function () { var a = normName(author), n = normName(pageName); if (!a || !n) return false; if (a === n) return true;
        var sh = a.length < n.length ? a : n, lg = a.length < n.length ? n : a; return sh.length >= 8 && lg.indexOf(sh + ' ') === 0 && lg.length - sh.length <= 12; })();
      // Facebook marks the post author's own comments "Автор" / "Author": the Page answering, whatever its name
      // (a brand post read under a location Page "Сладкарници Неделя (Сливен)" is answered by "Сладкарници Неделя")
      var byAuthor = Array.prototype.some.call(a.querySelectorAll('span, div'), function (el) {
        return /^(автор|author)$/i.test((el.textContent || '').trim()) && el.closest('[role="article"]') === a;
      });
      if (byAuthor) isPage = true;
      var lines = txt(a).split('\n').map(function (l) { return l.trim(); }).filter(Boolean);
      var body = lines.filter(function (l, i) {
        return !(i === 0 && l === author) && l !== '·' && !/^(\d+\s*(мин|ч|д|сед|г|m|h|d|w|y)\.?|отговор|харесване|reply|like|редактирано|edited|автор|author|най-активен фен|топ фен|top fan|нов участник|new member|\d+)$/i.test(l) && !/^·?\s*\d+\s*(мин|ч|д|сед|г)/.test(l);
      });
      var text = body.join('\n').replace(/(харесване|отговор|like|reply)+$/i, '').trim();
      var k = author + '|' + when + '|' + text.slice(0, 80);
      if (seen[k]) return; seen[k] = 1;
      var depth = replyTo || /^(отговор|reply)/i.test(m[1]) || a.parentElement.closest('[role="article"][aria-label]') ? 2 : 1;
      var tagsOnly = text && text.split(/\s{2,}|\n/).every(function (s) { return /^[A-ZА-Я][\p{L}'.-]+(\s+[A-ZА-Я][\p{L}'.-]+){0,3}$/u.test(s.trim()) || !s.trim(); });
      out.push({ author: author, text: text, date_text: when, depth: depth,
                 is_page_reply: isPage, by_post_author: byAuthor, reply_to: replyTo, tags_only: !!tagsOnly && !contentImages(a).length,
                 images: contentImages(a) });
    });
    return { found: !!root, comments: out };
  }

  // Ad Library: one Page's active ads (the URL with view_all_page_id), or nothing.
  function pageId() {
    var m = location.href.match(/[?&]id=(\d+)/);
    if (m) return m[1];
    var h = document.documentElement.innerHTML;
    m = h.match(/"pageID":"(\d+)"/) || h.match(/"page_id":"(\d+)"/) || h.match(/"userID":"(\d{8,})"/);
    return m ? m[1] : null;
  }

  function adsLibrary() {
    var lines = txt(document.body).split('\n').map(function (l) { return l.replace(/​/g, '').trim(); }).filter(Boolean);
    if (lines.some(function (l) { return /^(няма реклами, отговарящи|no ads match)/i.test(l); })) return { total: 0, ads: [] };
    var totalLine = lines.filter(function (l) { return /^~?\s*[\d\s.,]+\s*(резултат|results?)/i.test(l); })[0];
    var total = totalLine ? num(totalLine.replace(/^~/, '')) : null;
    var ads = [];
    for (var i = 0; i < lines.length; i++) {
      var idm = lines[i].match(/^(идентификатор на библиотеката|library id):\s*(\d+)/i);
      if (!idm) continue;
      var ad = { library_id: idm[2], status: /^(активна|active)$/i.test(lines[i - 1] || '') ? 'active' : (lines[i - 1] || '').toLowerCase(),
                 started: null, creatives: 1, advertiser: null, text: '', cta: null, link: null };
      var j = i + 1;
      for (; j < Math.min(lines.length, i + 12); j++) {
        var l = lines[j];
        var sm = l.match(/(стартирана е на|started running on)\s+(.+?)\s*(г\.)?$/i); if (sm) { ad.started = sm[2]; continue; }
        var cm = l.match(/^(\d+)\s+(реклами|ads)\s+(използва|use)/i); if (cm) { ad.creatives = parseInt(cm[1], 10); continue; }
        if (/^(спонсорирано|sponsored)$/i.test(l)) { ad.advertiser = lines[j - 1]; j++; break; }
      }
      var body = [];
      for (; j < lines.length; j++) {
        var b = lines[j];
        if (/^(активна|неактивна|active|inactive)$/i.test(b) && /^(идентификатор|library id)/i.test(lines[j + 1] || '')) break;
        if (/^(learn more|научете повече|shop now|пазарувайте|sign up|регистрация|book now|резервирайте|send message|изпращане на съобщение|order now|поръчайте|call now|обадете се|get offer|вземете оферта|see menu|вижте менюто|watch more|гледайте още|download|изтегляне|apply now|кандидатствайте)$/i.test(b)) { ad.cta = ad.cta || b; continue; }
        if (/^[A-Z0-9.-]+\.[A-Z]{2,}$/.test(b)) { ad.link = ad.link || b.toLowerCase(); continue; }
        body.push(b);
      }
      ad.text = body.join('\n').slice(0, 1500);
      ads.push(ad);
      i = j - 1;
    }
    return { total: total != null ? total : (ads.length || null), ads: ads };
  }

  F.scroll = scroll; F.sweep = sweep; F.needsSweep = needsSweep; F.pageSummary = pageSummary; F.transparency = transparency; F.parsePagePost = parsePagePost; F.pagePostEls = pagePostEls; F.stampTarget = stampTarget; F.setKnown = setKnown; F.goToMonth = goToMonth; F.readStamp = readStamp; F.stampTip = stampTip; F.scrollPosts = scrollPosts; F.collectedPosts = collectedPosts; F.dateIso = dateIso; F.postDialog = postDialog; F.commentRoot = commentRoot; F.openCommentsPanel = openCommentsPanel; F.hasComments = hasComments; F.expandComments = expandComments; F.postComments = postComments; F.pageId = pageId; F.adsLibrary = adsLibrary; F.webResults = webResults; F.extract = extract; F.extractPost = extractPost; F.pageState = pageState;
  F.searchResults = searchResults; F.tabState = tabState; F.reviewTotal = reviewTotal; F.recommendPct = recommendPct;
  F.reset = function () { window.__fbxAcc = null; window.__fbxState = null; window.scrollTo(0, 0); return true; };
  F.override = null;   // set by the override script: {version, notes}
  return F;
})();
