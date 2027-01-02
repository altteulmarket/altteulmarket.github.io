/* ============================================================================
 * 알뜰마켓 v4.0 Service Worker
 * ----------------------------------------------------------------------------
 * - index.html(화면 이동) · data.js·data-lite.js(가격 데이터) · data/chunks/*: Network-first
 *     → 온라인일 때는 항상 서버에서 새로 받아 가격이 묻지 않게 한다.
 *     → 오프라인이고 캐시에 남은 사본이 있으면 그것으로, 없으면 offline.html.
 * - img/ 상품 사진: Cache-first
 *     → 한 번 본 사진은 다시 받지 않아 데이터·배터리를 아낀다(최대 400장 유지).
 * - 앱 껍데기(offline.html · 아이콘 · manifest): 설치 시 미리 저장(Cache-first).
 * - 다른 도메인(쿠팡 링크 등) 요청은 가로채지 않는다.
 *
 * 배포 후 파일을 고칠 때는 CACHE_VERSION 문자열을 함께 올리면
 * 이전 버전 캐시가 activate 단계에서 자동으로 지워진다.
 * ========================================================================== */

var CACHE_VERSION = 'altteul-v4.0.28';
var CACHE_PREFIX = 'am-';
var CACHE_SHELL = CACHE_PREFIX + 'shell-' + CACHE_VERSION;   // 오프라인 껍데기·정적 자산
var CACHE_IMG = CACHE_PREFIX + 'img-' + CACHE_VERSION;       // 상품 사진 (Cache-first)
var CACHE_RUNTIME = CACHE_PREFIX + 'runtime-' + CACHE_VERSION; // data.js 등 최신 사본

var MAX_IMAGE_ENTRIES = 400;

/* 미리 저장할 파일 — Service Worker 위치(scope) 기준 상대 경로 */
var PRECACHE_FILES = [
  './offline.html',
  './manifest.webmanifest',
  './icons/icon-192.png',
  './icons/icon-512.png',
  './icons/icon-maskable-512.png',
  './icons/apple-touch-icon.png'
];

function absUrl(relPath) {
  /* 상대 경로를 scope 기준 절대 URL로 바꾼다(하위 경로 배포도 안전). */
  return new URL(relPath, self.registration.scope).href;
}

/* 오프라인 안내 화면 주소 */
var OFFLINE_URL = absUrl('./offline.html');

/* ============================ install ===================================== */
self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(CACHE_SHELL).then(function (cache) {
      /* 파일 하나가 없어도 설치는 실패하지 않게 각각 try */
      return Promise.all(PRECACHE_FILES.map(function (rel) {
        var url = absUrl(rel);
        return fetch(new Request(url, { cache: 'no-cache' }))
          .then(function (res) {
            if (res && res.ok) return cache.put(url, res);
          })
          .catch(function () { /* 없는 파일은 건너뜀 */ });
      }));
    }).then(function () {
      return self.skipWaiting();
    })
  );
});

/* ============================ activate ==================================== */
self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (key) {
        if (key.indexOf(CACHE_PREFIX) === 0 &&
            key.indexOf(CACHE_SHELL) === -1 &&
            key.indexOf(CACHE_IMG) === -1 &&
            key.indexOf(CACHE_RUNTIME) === -1) {
          return caches.delete(key); /* 이전 버전 캐시 정리 */
        }
      }));
    }).then(function () {
      return self.clients.claim();
    })
  );
});

/* ============================ helpers ===================================== */
function isCacheable(res) {
  return !!res && res.ok && (res.type === 'basic' || res.type === 'default');
}

function putInCache(cacheName, request, response) {
  if (!isCacheable(response)) return;
  var copy = response.clone();
  caches.open(cacheName).then(function (cache) {
    cache.put(request, copy).catch(function () {});
  }).catch(function () {});
}

function trimCache(cacheName, maxEntries) {
  caches.open(cacheName).then(function (cache) {
    return cache.keys().then(function (keys) {
      if (keys.length <= maxEntries) return;
      var extra = keys.length - maxEntries;
      return Promise.all(keys.slice(0, extra).map(function (k) { return cache.delete(k); }));
    });
  }).catch(function () {});
}

/* Network-first (data.js · 기타 같은 도메인 파일) */
function networkFirst(request, cacheName) {
  return fetch(request, { cache: 'no-cache' }).then(function (res) {
    if (isCacheable(res)) putInCache(cacheName, request, res);
    return res;
  }).catch(function () {
    return caches.match(request, { ignoreSearch: true }).then(function (hit) {
      if (hit) return hit;
      return new Response('', { status: 504, statusText: 'offline' });
    });
  });
}

/* Network-first for 화면 이동(index.html) — 오프라인이면 offline.html 안내 */
function networkFirstNavigation(request) {
  return fetch(request, { cache: 'no-cache' }).then(function (res) {
    if (isCacheable(res)) putInCache(CACHE_RUNTIME, request, res);
    return res;
  }).catch(function () {
    return caches.open(CACHE_SHELL).then(function (cache) {
      return cache.match(OFFLINE_URL);
    }).then(function (hit) {
      if (hit) return hit;
      return new Response(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
        '<title>오프라인 — 알뜰마켓</title><body style="font-family:sans-serif;text-align:center;padding:48px 20px">' +
        '<h1>인터넷 연결이 끊겼어요</h1><p>연결된 뒤 다시 열어 주세요.</p>' +
        '<button onclick="location.reload()" style="font-size:18px;padding:14px 24px">다시 연결하기</button></body>',
        { status: 200, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
      );
    });
  });
}

/* Cache-first (상품 사진 · 앱 껍데기) */
function cacheFirst(request, cacheName, maxEntries) {
  return caches.match(request, { ignoreSearch: true }).then(function (hit) {
    if (hit) return hit;
    return fetch(request).then(function (res) {
      if (isCacheable(res)) {
        var copy = res.clone();
        caches.open(cacheName).then(function (cache) {
          cache.put(request, copy).then(function () {
            if (maxEntries) trimCache(cacheName, maxEntries);
          }).catch(function () {});
        });
      }
      return res;
    });
  });
}

/* ============================ fetch ======================================= */
self.addEventListener('fetch', function (event) {
  var request = event.request;
  if (request.method !== 'GET') return;

  var url;
  try { url = new URL(request.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return;   /* 외부(쿠팡·GA 등)는 손대지 않음 */
  if (request.headers.has('range')) return;          /* 부분 요청은 그대로 통과 */

  /* 1) 화면 이동 → Network-first, 오프라인 시 offline.html */
  if (request.mode === 'navigate') {
    event.respondWith(networkFirstNavigation(request));
    return;
  }

  var path = url.pathname;

  /* 2) data.js·data-lite.js(가격) · data/chunks/* · index.html 직접 요청 → Network-first */
  if (/\/data\.js$/i.test(path) || /\/data-lite\.js$/i.test(path) || /\/data\/chunks\//i.test(path) ||
      /\/index\.html$/i.test(path) || path === '/' || /\/$/.test(path)) {
    event.respondWith(networkFirst(request, CACHE_RUNTIME));
    return;
  }

  /* 3) 상품 사진 img/ → Cache-first */
  if (/\/img\//i.test(path)) {
    event.respondWith(cacheFirst(request, CACHE_IMG, MAX_IMAGE_ENTRIES));
    return;
  }

  /* 4) 앱 껍데기(아이콘 · manifest · offline) → Cache-first */
  if (/\/icons\//i.test(path) ||
      /\/(manifest\.webmanifest|offline\.html)$/i.test(path)) {
    event.respondWith(cacheFirst(request, CACHE_SHELL));
    return;
  }

  /* 5) 그 밖의 같은 도메인 요청 → Network-first (실패 시 캐시) */
  event.respondWith(networkFirst(request, CACHE_RUNTIME));
});

/* ============================ message ===================================== */
self.addEventListener('message', function (event) {
  var data = event.data || {};
  if (data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  } else if (data.type === 'CLEAR_IMAGE_CACHE') {
    caches.delete(CACHE_IMG);
  } else if (data.type === 'GET_VERSION' && event.ports && event.ports[0]) {
    event.ports[0].postMessage({ version: CACHE_VERSION });
  }
});
