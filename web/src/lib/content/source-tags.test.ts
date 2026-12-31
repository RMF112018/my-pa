import { describe, expect, it } from "vitest";
import { withoutRecordIds } from "./source-tags";

const MAIL = `cmsg_${"a1".repeat(16)}`;
const TASK = `tsk_${"b2".repeat(16)}`;
const SAID = "Email from Alice Smith at 9:14 AM on 12/30/2026 with subject Crane";

describe("withoutRecordIds", () => {
  it.each([
    [`Late [${MAIL} | ${SAID}].`, `Late [${SAID}].`],
    [`| x | [${MAIL} \\| ${SAID}] |`, `| x | [${SAID}] |`],
    [`[${MAIL}, ${TASK} | ${SAID}]`, `[${SAID}]`],
    [`[${MAIL} | email_Crane_Alice_12/30/26_09:14]`, "[Email from Alice at 9:14 AM on 12/30/2026 with subject Crane]"],
    [`[${MAIL} | email_Crane_A_B_Alice_12/30/26_09:14]`, "[Email Crane A B Alice 12/30/26 09:14]"],
    [`[mtg_${"c3".repeat(16)} | notes_OAC_12/30/26_13:05]`, "[Notes from the meeting OAC at 1:05 PM on 12/30/2026]"],
    [`[isnp_${"c3".repeat(16)} | pul_1234_Look Ahead_12/30/26]`, "[Report Look Ahead of 12/30/2026 for project 1234]"],
    [`[rpt_${"c3".repeat(16)} | report_Daily_12/30/26]`, "[Report Daily of 12/30/2026]"],
    [`[sact_${"c3".repeat(16)} | sch_act_1234_A1020_Pour]`, "[Schedule activity A1020 Pour, project 1234]"],
    [`[ent_${"c3".repeat(16)} | entity_Alice Smith_person]`, "[Person Alice Smith]"],
    [`[ent_${"c3".repeat(16)} | entity_Alice Smith_unknown]`, "[Contact Alice Smith]"],
    [`[nbrd_${"c3".repeat(16)} | notebook_OAC_12/30/26]`, "[Handwritten notes in the notebook OAC of 12/30/2026]"],
    [`photo_${"a1".repeat(12)}.jpg`, `photo_${"a1".repeat(12)}.jpg`],
    [`[photo](https://h.test/photo_${"a1".repeat(12)}.jpg)`, `[photo](https://h.test/photo_${"a1".repeat(12)}.jpg)`],
    ["[file: https://h.test/s/My%20Plan.pdf | page:4]", "[File My Plan.pdf, page 4]"],
    ["[file: https://h.test/s/Plan.pdf]", "[File Plan.pdf]"],
    ["[file: https://h.test/s/1 | Plan.pdf | external_reference]", "[File Plan.pdf, external reference]"],
    ["[drive/x.pdf | file_x.pdf | page:4]", "[File x.pdf, page 4]"],
    [`Late [${MAIL}] now`, "Late  now"],
    [`See ${TASK}.`, "See a record."],
    [`[the mail](https://h.test/m/${MAIL})`, "the mail"],
    ["[file: https://h.test/s/Plan.pdf | File Plan.pdf, page 3]", "[File Plan.pdf, page 3]"],
    ["[nas_x/A B/Plan.pdf | File Plan.pdf]", "[File Plan.pdf]"],
    ["[text](https://h.test/a) and a_plain_word [x]", "[text](https://h.test/a) and a_plain_word [x]"],
  ])("%s", (stored, shown) => {
    expect(withoutRecordIds(stored)).toBe(shown);
  });
});
