import { Component, computed, effect, inject, input, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Attachments } from '../tasks/attachments';
import { References } from '../references';
import { Store } from '../store';
import { Icon } from '../icon';
interface Event {
  at: string;
  actor: string;
  text: string;
  item: string;
}
@Component({
  selector: 'lab-records',
  imports: [FormsModule, DatePipe, Icon, Attachments, References],
  templateUrl: './records.html',
  styleUrl: './records.css',
})
export class Records {
  readonly store = inject(Store);
  readonly view = input.required<string>();
  readonly events = signal<Event[]>([]);
  readonly activityKey = computed(() =>
    [this.store.board()?.rev, this.store.team().messages.at(-1)?.id].join('/'),
  );
  readonly filter = signal('open');
  readonly questions = computed(() =>
    (this.store.board()?.questions ?? [])
      .filter((q) => !this.filter() || q.state === this.filter())
      .slice()
      .reverse(),
  );
  readonly bundles = computed(() =>
    (this.store.board()?.bundles ?? []).map((b) => ({
      ...b,
      tasks: this.store.items().filter((t) => t.bundle === b.id),
    })),
  );
  pictures: string[] = [];
  replyPictures: Record<string, string[]> = {};
  title = '';
  context = '';
  readonly search = signal('');
  readonly related = signal<string[]>([]);
  readonly matches = computed(() => {
    const terms = this.search().trim().toLowerCase().split(/\s+/);
    return terms[0]
      ? this.store
          .items()
          .filter(
            (t) =>
              !this.related().includes(t.id) &&
              terms.every((word) => (t.id + ' ' + t.title).toLowerCase().includes(word)),
          )
          .slice(0, 8)
      : [];
  });
  attach(id: string) {
    this.related.update((ids) => [...ids, id]);
    this.search.set('');
  }
  detach(id: string) {
    this.related.update((ids) => ids.filter((x) => x !== id));
  }
  reply: Record<string, string> = {};
  creation = false;
  busy = false;
  constructor() {
    effect((cleanup) => {
      if (this.view() !== 'activity' || !this.activityKey()) return;
      let cancelled = false;
      cleanup(() => {
        cancelled = true;
      });
      void this.store
        .request<Event[]>('GET', 'activity')
        .then((rows) => {
          if (!cancelled) this.events.set(rows);
        })
        .catch((e) => this.store.report(e));
    });
    effect(() => {
      this.view();
      this.creation = false;
      this.title = '';
      this.context = '';
      this.related.set([]);
      this.search.set('');
    });
  }
  evidenceUrl(url: string) {
    if (/^https?:\/\//i.test(url)) return url;
    const [path, fragment] = url.split('#');
    return (
      'file?path=' + encodeURIComponent(path) + (fragment ? '#' + encodeURIComponent(fragment) : '')
    );
  }
  readonly states: Record<string, string> = {
    open: 'Needs answer',
    answered: 'Answered',
    closed: 'Closed',
  };
  counts = computed(() => {
    const q = this.store.board()?.questions || [];
    return {
      open: q.filter((x) => x.state === 'open').length,
      answered: q.filter((x) => x.state === 'answered').length,
      closed: q.filter((x) => x.state === 'closed').length,
    };
  });
  async create() {
    if (this.busy) return;
    this.busy = true;
    try {
      const question = this.view() === 'questions';
      if (
        await this.store.change(
          'POST',
          question ? 'questions' : 'bundles',
          question
            ? {
                title: this.title,
                context: this.context,
                images: this.pictures,
                items: this.related(),
                by: this.store.actor() || 'human',
              }
            : { title: this.title, description: this.context },
        )
      ) {
        this.title = '';
        this.context = '';
        this.related.set([]);
        this.search.set('');
        this.pictures = [];
        this.creation = false;
      }
    } finally {
      this.busy = false;
    }
  }
  async answer(id: string) {
    if (this.busy) return;
    this.busy = true;
    try {
      if (
        await this.store.change('POST', 'questions/' + id + '/replies', {
          text: this.reply[id] || '',
          images: this.replyPictures[id] || [],
          by: this.store.actor() || 'owner',
        })
      ) {
        this.reply[id] = '';
        this.replyPictures[id] = [];
      }
    } finally {
      this.busy = false;
    }
  }
}
