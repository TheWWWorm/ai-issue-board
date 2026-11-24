import { Component, computed, input } from '@angular/core';
import { recordLink, References } from '../references';

interface Part {
  kind: 'text' | 'link' | 'picture' | 'code' | 'bold' | 'italic';
  text: string;
  href?: string;
}

const markup =
  /(`[^`\n]+`)|(!?)\[([^\]\n]*)\]\(([^)\s]+)\)|<img\b[^>]*?src="([^"]+)"[^>]*>|\*\*([^*\n]+)\*\*|(https?:\/\/[^\s<>)\]]+)|\*([^*\s][^*\n]*)\*/gi;
const hostedPicture =
  /^https:\/\/(github\.com\/user-attachments\/|([a-z-]+\.)?user-images\.githubusercontent\.com\/)/i;

function inline(text: string, base: string): Part[] {
  const parts: Part[] = [];
  let offset = 0;
  for (const match of text.matchAll(markup)) {
    if (match.index > offset) parts.push({ kind: 'text', text: text.slice(offset, match.index) });
    const [, code, picture, caption, url, image, bold, link, italic] = match;
    if (code) parts.push({ kind: 'code', text: code.slice(1, -1) });
    else if (bold || italic) parts.push({ kind: bold ? 'bold' : 'italic', text: bold || italic });
    else {
      const target = url || image || link;
      const href = recordLink(target, base);
      const showImage = (picture || image) && hostedPicture.test(target);
      parts.push({
        kind: showImage ? 'picture' : href ? 'link' : 'text',
        href,
        text: caption || (showImage ? 'Attached image' : target),
      });
    }
    offset = match.index + match[0].length;
  }
  if (offset < text.length) parts.push({ kind: 'text', text: text.slice(offset) });
  return parts;
}

@Component({
  selector: 'lab-source-content',
  imports: [References],
  templateUrl: './source-content.html',
  styleUrl: './source-content.css',
})
export class SourceContent {
  readonly text = input.required<string>();
  readonly base = input('');
  readonly blocks = computed(() =>
    this.text()
      .replace(/\r/g, '')
      .split('```')
      .map((chunk, index) =>
        index % 2
          ? { code: chunk.replace(/^[\w-]*\n/, ''), parts: [] }
          : { code: '', parts: inline(chunk, this.base()) },
      ),
  );
}
