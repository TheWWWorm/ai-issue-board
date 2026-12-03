import { Component, DestroyRef, ElementRef, inject, input, signal, viewChild } from '@angular/core';
import { DatePipe } from '@angular/common';
import { ActivityLine } from '../models';
import { Store } from '../store';

/** Live log of what one worker reports while it works: files read and edited, commands, checks, pushes. */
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

  constructor() {
    queueMicrotask(() => this.poll());
    this.timer = window.setInterval(() => this.poll(), 2000);
    inject(DestroyRef).onDestroy(() => clearInterval(this.timer));
  }

  /** Show the item code where the worker moves on to another issue. */
  heading(index: number) {
    const lines = this.lines();
    return lines[index].item && lines[index].item !== lines[index - 1]?.item
      ? lines[index].item
      : '';
  }

  local(at: string) {
    return at.includes('T') ? at : at.replace(' ', 'T') + 'Z';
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
      this.lines.update((old) => [...old, ...fresh].slice(-1500));
      if (following) requestAnimationFrame(() => box && (box.scrollTop = box.scrollHeight));
    } catch {
      // The board's connection indicator already covers an unreachable host.
    } finally {
      this.polling = false;
    }
  }
}
