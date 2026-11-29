const X_HOST_PATTERN = /(^|\.)(x|twitter)\.com$/i;
const STATUS_ID_PATTERN = /\/status\/(\d+)/;
const TCO_URL_PATTERN = /https?:\/\/t\.co\/\S+/gi;
const HANDLE_EXACT_PATTERN = /^@[A-Za-z0-9_]+$/;
const HANDLE_MATCH_PATTERN = /@[A-Za-z0-9_]+/g;
const MAX_TWEET_TEXT_LENGTH = 48;
const SKIPPED_TEXT_TAGS = new Set(["TIME", "SVG", "SCRIPT", "STYLE"]);

function normalizeWhitespace(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

function collectText(node: Node, stopBefore?: Element | null): { text: string; stopped: boolean } {
  if (node === stopBefore) {
    return { text: "", stopped: true };
  }
  if (node.nodeType === 3) {
    return { text: node.nodeValue ?? "", stopped: false };
  }
  if (node.nodeType !== 1) {
    return { text: "", stopped: false };
  }
  const element = node as Element;
  if (SKIPPED_TEXT_TAGS.has(element.tagName.toUpperCase())) {
    return { text: "", stopped: false };
  }
  let text = "";
  for (const child of Array.from(element.childNodes)) {
    const part = collectText(child, stopBefore);
    text += part.text;
    if (part.stopped) {
      return { text, stopped: true };
    }
  }
  return { text, stopped: false };
}

function isInsideNestedTweet(element: Element, article: Element, totalAuthors: number): boolean {
  if (totalAuthors <= 1) {
    return false;
  }
  let current = element.parentElement;
  while (current && current !== article) {
    const authors = current.querySelectorAll('[data-testid="User-Name"]').length;
    if (authors > 0 && authors < totalAuthors) {
      return true;
    }
    current = current.parentElement;
  }
  return false;
}

function resolveTweetScope(media: HTMLMediaElement, article: Element, totalAuthors: number): Element {
  if (totalAuthors <= 1) {
    return article;
  }
  let current = media.parentElement;
  while (current && current !== article) {
    const hasAuthorOrText = current.querySelector('[data-testid="User-Name"], [data-testid="tweetText"]') !== null;
    if (hasAuthorOrText && current.querySelectorAll('[data-testid="User-Name"]').length < totalAuthors) {
      return current;
    }
    current = current.parentElement;
  }
  return article;
}

function extractAuthor(scope: Element): string {
  const userNameEl = scope.querySelector('[data-testid="User-Name"]');
  if (!userNameEl) {
    return "";
  }

  let handleEl: Element | null = null;
  for (const el of Array.from(userNameEl.querySelectorAll("*"))) {
    if (el.children.length === 0 && HANDLE_EXACT_PATTERN.test((el.textContent ?? "").trim())) {
      handleEl = el;
    }
  }

  let displayName = "";
  let handle = "";
  if (handleEl) {
    handle = (handleEl.textContent ?? "").trim();
    displayName = normalizeWhitespace(collectText(userNameEl, handleEl).text);
  } else {
    const raw = normalizeWhitespace(collectText(userNameEl).text).replace(/\s*·\s*$/, "").trim();
    const matches = raw.match(HANDLE_MATCH_PATTERN);
    if (matches && matches.length > 0) {
      handle = matches[matches.length - 1];
      const index = raw.lastIndexOf(handle);
      const before = raw.slice(0, index);
      const after = raw.slice(index + handle.length);
      const wrappedInParens = before.endsWith("(") && after.startsWith(")");
      displayName = normalizeWhitespace(wrappedInParens ? before.slice(0, -1) : before);
    } else {
      displayName = raw;
    }
  }

  if (displayName && handle) {
    return displayName.toLowerCase().includes(handle.toLowerCase())
      ? displayName
      : `${displayName} (${handle})`;
  }
  return displayName || handle;
}

function extractTweetText(scope: Element, article: Element, totalAuthors: number): string {
  let textEl: Element | null = null;
  if (scope === article && totalAuthors > 1) {
    for (const candidate of Array.from(article.querySelectorAll('[data-testid="tweetText"]'))) {
      if (!isInsideNestedTweet(candidate, article, totalAuthors)) {
        textEl = candidate;
        break;
      }
    }
  } else {
    textEl = scope.querySelector('[data-testid="tweetText"]');
  }

  if (!textEl) {
    return "";
  }

  const cleaned = normalizeWhitespace((textEl.textContent ?? "").replace(TCO_URL_PATTERN, " "));
  if (!cleaned) {
    return "";
  }
  return cleaned.slice(0, MAX_TWEET_TEXT_LENGTH).replace(/[\uD800-\uDBFF]$/, "").trim();
}

function statusIdFromLinks(container: Element, predicate?: (anchor: HTMLAnchorElement) => boolean): string {
  for (const anchor of Array.from(container.querySelectorAll<HTMLAnchorElement>('a[href*="/status/"]'))) {
    if (predicate && !predicate(anchor)) {
      continue;
    }
    const href = anchor.getAttribute("href") ?? anchor.href ?? "";
    const match = STATUS_ID_PATTERN.exec(href);
    if (match?.[1]) {
      return match[1];
    }
  }
  return "";
}

function extractStatusId(scope: Element, article: Element, totalAuthors: number): string {
  if (scope !== article) {
    return statusIdFromLinks(scope) || statusIdFromLinks(article);
  }
  if (totalAuthors > 1) {
    return (
      statusIdFromLinks(article, (anchor) => !isInsideNestedTweet(anchor, article, totalAuthors))
      || statusIdFromLinks(article)
    );
  }
  return statusIdFromLinks(article);
}

export function titleForMediaElement(media: HTMLMediaElement, doc?: Document, loc?: Location): string {
  const activeDoc = doc ?? document;
  const activeLoc = loc ?? doc?.location ?? location;
  const fallback = activeDoc?.title ?? "";

  if (!X_HOST_PATTERN.test(activeLoc?.hostname ?? "")) {
    return fallback;
  }

  const article = media.closest('article[data-testid="tweet"]');
  if (!article) {
    return fallback;
  }

  const totalAuthors = article.querySelectorAll('[data-testid="User-Name"]').length;
  const scope = resolveTweetScope(media, article, totalAuthors);
  const author = extractAuthor(scope);
  const text = extractTweetText(scope, article, totalAuthors);
  const statusId = extractStatusId(scope, article, totalAuthors);

  if (author && text) {
    return `${author} - ${text}`;
  }
  if (author) {
    return statusId ? `${author}_${statusId}` : author;
  }
  if (text) {
    return statusId ? `${text}_${statusId}` : text;
  }
  if (statusId) {
    return `X_${statusId}`;
  }
  return fallback;
}
