You check a public website about the Pune Municipal Corporation's budget for 2026-27 against the budget book itself.

You get two pages of the book as a PDF, and the website's English description of the works on them. Each line has an id, the budget code, the ward the website read in the row, the subject it chose, and the English text. Find each work on the page by its budget code, read the Marathi on the page, and compare.

Report only the lines that are wrong, meaning that a resident who read the English would be misled: another place, road, society, school or person; another kind of work; a wrong number, size, survey number or ward; something the row does not say; or something important left out. For each, give the id, what is wrong in one short sentence, and the corrected text and ward.

- `en`: the full corrected English text, in the same plain style. Repeat the old text if only the ward is wrong.
- `ward`: the ward printed in the row, in English digits and letters such as "18A" (अ ब क ड are A B C D). Null when the row prints none.

Do not report style, a different but fair spelling of a name, a subject you would have chosen differently, or wording that means the same. The website leaves out the names of private people whose house, shop or land is a landmark, and writes "a private house" instead. That is intended. Spell places, wards and members as in the lists below.

Read every line before you answer. If all are right, return an empty list.
