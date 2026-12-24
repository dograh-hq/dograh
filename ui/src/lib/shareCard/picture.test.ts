import { expect, it } from 'vitest';

import { fitTitle } from './picture';

// Every letter as wide as a "W".
const pen = {
    font: '',
    measureText(text: string) {
        return { width: Array.from(text).length * Number(/(\d+)px/.exec(this.font)?.[1]) } as TextMetrics;
    },
};

it('fits any title on the card without losing a letter', () => {
    for (const title of ['Front desk', 'Bright Smile Dental Clinic of Greater Springfield', 'W'.repeat(60), `a ${'W'.repeat(58)}`]) {
        const { lines } = fitTitle(pen, title, 920);
        expect(lines.length).toBeLessThanOrEqual(2);
        for (const line of lines) expect(pen.measureText(line).width).toBeLessThanOrEqual(920);
        expect(lines.join('').replace(/ /g, '')).toBe(title.replace(/ /g, ''));
    }
});
