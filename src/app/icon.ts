import { Component, input } from '@angular/core';

@Component({
  selector: 'lab-icon',
  template: '',
  host: { 'aria-hidden': 'true', '[style.mask-image]': '"url(/icons/" + name() + ".svg)"' },
  styles: [
    ':host{display:inline-block;flex:none;width:1.12em;height:1.12em;background:currentColor;mask-size:contain;mask-position:center;mask-repeat:no-repeat}',
  ],
})
export class Icon {
  name = input.required<string>();
}
