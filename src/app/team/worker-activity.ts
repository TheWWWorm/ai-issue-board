import {
  Component,
  computed,
  DestroyRef,
  ElementRef,
  inject,
  input,
  signal,
  viewChild,
} from '@angular/core';
import { DatePipe } from '@angular/common';
import { ActivityLine } from '../models';
import { Store } from '../store';

interface Row extends ActivityLine {
  heading: string;
  name: string;
  args: string;
  diff: boolean;
  shown: string[];
  hidden: string[];
}

/** Live log of a worker in the style of Claude Code's terminal: what it says, each tool call and its result. */
@Component({
  selector: 'lab-worker-activity',
  imports: [DatePipe],
  templateUrl: './worker-activity.html',
  styleUrl: './worker-activity.css',
})
export class WorkerActivity {
  readonly store = inject(Store);
  readonly worker = input.required<string>();
  readonly lines = signal<ActivityLine[]>([]);
  readonly loaded = signal(false);
  readonly paused = signal(false);
  private readonly log = viewChild<ElementRef<HTMLElement>>('log');
  private timer = 0;
  private polling = false;

  readonly rows = computed<Row[]>(() =>
    this.lines().map((line, i, all) => {
      const call = line.kind === 'tool' ? /^([^(]+)\((.*)\)$/s.exec(line.text) : null;
      const diff = line.kind === 'result' && /^(Updated|Wrote) /.test(line.text);
      const body = line.body ? line.body.split('\n') : [];
      // Like the terminal: a few lines of output, the rest one click away. Diffs show more.
      const keep = diff || line.text === 'Update Todos' ? 16 : 3;
      return {
        ...line,
        heading: line.item && line.item !== all[i - 1]?.item ? line.item : '',
        name: call ? call[1] : line.text,
        args: call ? call[2] : '',
        diff,
        shown: body.slice(0, keep),
        hidden: body.slice(keep),
      };
    }),
  );

  constructor() {
    queueMicrotask(() => this.poll());
    this.timer = window.setInterval(() => this.poll(), 2000);
    inject(DestroyRef).onDestroy(() => clearInterval(this.timer));
  }

  local(at: string) {
    return at.includes('T') ? at : at.replace(' ', 'T') + 'Z';
  }

  lineClass(row: Row, text: string) {
    if (!row.diff) return '';
    return text.startsWith('+') ? 'add' : text.startsWith('-') ? 'del' : '';
  }

  async poll() {
    if (this.polling || this.paused()) return;
    this.polling = true;
    try {
      const after = this.lines().at(-1)?.id || 0;
      const fresh = await this.store.request<ActivityLine[]>(
        'GET',
        'team/activity?worker=' + encodeURIComponent(this.worker()) + '&after=' + after,
      );
      this.loaded.set(true);
      if (!fresh.length) return;
      const box = this.log()?.nativeElement;
      const following = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 40;
      this.lines.update((old) =>
        [...old, ...fresh.map((l) => ({ ...l, kind: l.kind || 'step', body: l.body || '' }))].slice(
          -1500,
        ),
      );
      if (following) requestAnimationFrame(() => box && (box.scrollTop = box.scrollHeight));
    } catch {
      // The board's connection indicator already covers an unreachable host.
    } finally {
      this.polling = false;
    }
  }
}
