import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { UploadTemplateDialog } from "./UploadTemplateDialog";

const reply = (status: number, body: unknown) => ({ ok: status < 400, status, json: async () => body });

it("shows the reason for every skipped row, then the import's warnings", async () => {
  const rejected = Array.from({ length: 23 }, (_, i) => ({ row: 11 + i, reason: `has reason ${i}`, text: `Item ${i}` }));
  const result = { manifest: { id: "m1" }, summary: { lines_skipped: 23, lines_imported: 1, lines_in_file: 24, warnings: ["Row 10: no cost is given"] } };
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(reply(422, { detail: { message: "23 rows can't be imported.", rejected, importable: 1, warnings: [] } }))
    .mockResolvedValueOnce(reply(200, result));
  vi.stubGlobal("fetch", fetchMock);
  const onCreated = vi.fn();
  const { container } = render(<UploadTemplateDialog onCreated={onCreated} onClose={() => {}} />);
  fireEvent.change(container.querySelector("input[type=file]")!, { target: { files: [new File(["x"], "m.xlsx")] } });
  fireEvent.click(screen.getByText("Upload & Classify"));

  const go = await screen.findByText("Import 1 line without these 23 rows");
  for (const r of rejected) expect(screen.getByText(`Row ${r.row} ${r.reason}: ${r.text}`)).toBeTruthy();

  fireEvent.click(go);
  expect(await screen.findByText("Row 10: no cost is given")).toBeTruthy();
  expect((fetchMock.mock.calls[1][1].body as FormData).get("leave_out_rows")).toBe(rejected.map(r => r.row).join(","));
  expect(onCreated).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("Open manifest"));
  expect(onCreated).toHaveBeenCalledWith(result);
});
