import SwiftUI

/// The desktop returns checklist text and recorded statuses alone, bound to the exact message's session.
struct MailPlan: Decodable {
    struct Step: Decodable {
        let text: String
        let status: String
        var label: String {
            switch status {
            case "completed": return "Completed"
            case "in_progress": return "Current"
            case "pending": return "Upcoming"
            case "not_run": return "Not run"
            default: return "Completion unknown"
            }
        }
    }
    let availability: String
    let agent: String?
    let source: String?
    let updatedAt: Double?
    let stale: Bool?
    let note: String
    let steps: [Step]

    var summary: String {
        if stale == true { return "Older record" }
        if availability == "available" {
            return steps.first { $0.status == "in_progress" }?.text ?? "Recorded checklist"
        }
        return availability == "absent" ? "No recorded plan" : "Unavailable"
    }
}

struct MailPlanAnswer: Decodable {
    let thread: String
    let key: String
    let plan: MailPlan
}

/// Each reader has its own selection and request generation; a late answer cannot become another sender's plan.
@MainActor
final class MailPlanModel: ObservableObject {
    @Published private(set) var plan: MailPlan?
    @Published private(set) var note = ""
    private var selection: [String] = []
    private var generation = 0
    private var busy = false

    func refresh(thread: String, key: String?, call: MailModel.Call) {
        let next = [thread, key ?? ""]
        if next != selection {
            selection = next
            generation += 1
            busy = false
            plan = nil
            note = key?.hasPrefix("s") == true ? "Checking…" : "Select an agent's message to see its plan."
        }
        guard let key = key, key.hasPrefix("s"), !busy else { return }
        busy = true
        generation += 1
        let n = generation
        call(["action": "mail_plan", "thread": thread, "key": key]) { [weak self] obj, err in
            guard let self = self, n == self.generation else { return }
            self.busy = false
            let (answer, why) = Actions.decodeAnswer(obj, err, key: nil, as: MailPlanAnswer.self)
            guard let answer = answer, answer.thread == thread, answer.key == key else {
                self.note = "Plan could not be refreshed. " + (why ?? "The answer named another message.")
                return
            }
            self.plan = answer.plan
            self.note = ""
        }
    }
}

/// Beside a wide document, or collapsed above a narrow one. The source's time is independent of the mail's time.
struct MailPlanView: View {
    @ObservedObject var model: MailPlanModel
    let compact: Bool
    @Environment(\.zoom) private var z
    @State private var expanded = false

    var body: some View {
        if compact {
            DisclosureGroup(isExpanded: $expanded) {
                ScrollView { content }.frame(maxHeight: 240 * z)
            } label: {
                Text("Latest plan").fontWeight(.semibold)
                Text(model.plan?.summary ?? model.note).foregroundStyle(.secondary).lineLimit(1)
            }
            .font(.system(size: 12 * z)).padding(12 * z)
        } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 14 * z) {
                    Text("Latest plan").font(.system(size: 15 * z, weight: .semibold))
                    content
                }.padding(16 * z)
            }.frame(width: 280 * z)
        }
    }

    var content: some View {
        VStack(alignment: .leading, spacing: 12 * z) {
            if !model.note.isEmpty { Text(model.note).foregroundStyle(.secondary) }
            if let p = model.plan {
                Text([p.agent, p.source].compactMap { $0 }.joined(separator: " · ")).fontWeight(.medium)
                Text(p.updatedAt.map { "Updated " + MailFmt.at($0, now: Date()) } ?? "Update time unknown")
                    .foregroundStyle(.secondary)
                if p.stale == true { Text("May be out of date.").foregroundStyle(.orange) }
                if !p.note.isEmpty { Text(p.note).foregroundStyle(.secondary) }
                ForEach(Array(p.steps.enumerated()), id: \.offset) { i, step in
                    HStack(alignment: .top, spacing: 10 * z) {
                        Text(step.status == "completed" ? "✓" : step.status == "in_progress" ? "●" :
                                step.status == "pending" ? String(i + 1) : step.status == "not_run" ? "–" : "?")
                            .frame(width: 18 * z).foregroundStyle(step.status == "in_progress" ? Color.accentColor : .secondary)
                        VStack(alignment: .leading, spacing: 3 * z) {
                            Text(step.text).strikethrough(step.status == "completed")
                                .fontWeight(step.status == "in_progress" ? .semibold : .regular)
                            Text(step.label).font(.system(size: 10 * z)).foregroundStyle(.secondary)
                        }
                        Spacer(minLength: 0)
                    }
                    .foregroundStyle(["completed", "not_run"].contains(step.status) ? Color.secondary : .primary)
                    .padding(8 * z)
                    .background(step.status == "in_progress" ? Color.accentColor.opacity(0.1) : .clear)
                    .cornerRadius(6 * z)
                }
            }
        }
        .font(.system(size: 12 * z)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
    }
}

@MainActor
enum MailPlanTest {
    static func run(_ check: (Bool, String) -> Void) {
        check(MailPlan.Step(text: "Stopped experiment", status: "not_run").label == "Not run",
              "explicitly unexecuted experiments have their own label")
        let model = MailPlanModel()
        var waiting: [(request: [String: Any], done: @MainActor ([String: Any]?, String?) -> Void)] = []
        let call: MailModel.Call = { req, done in waiting.append((req, done)) }
        func answer(_ i: Int, _ thread: String, _ key: String, _ text: String) {
            waiting[i].done(["ok": true, "thread": thread, "key": key, "plan": [
                "availability": "available", "note": "", "steps": [["text": text, "status": "in_progress"]]]], nil)
        }
        model.refresh(thread: "A", key: "s1", call: call)
        model.refresh(thread: "A", key: "s1", call: call)
        check(waiting.count == 1, "plan waits for its current request")
        model.refresh(thread: "A", key: "s2", call: call)
        answer(0, "A", "s1", "Wrong sender")
        check(model.plan == nil, "an old message's plan is dropped")
        answer(1, "A", "s2", "Actual sender")
        check(model.plan?.summary == "Actual sender", "the selected message's plan decodes")
        model.refresh(thread: "A", key: "s2", call: call)
        waiting[2].done(nil, "offline")
        check(model.plan?.summary == "Actual sender" && model.note.contains("offline"), "a failed refresh is explicit")
        model.refresh(thread: "B", key: "s2", call: call)
        answer(3, "A", "s2", "Wrong thread")
        check(model.plan == nil && model.note.contains("another message"), "an answer for another thread is refused")
        model.refresh(thread: "B", key: "i1", call: call)
        check(model.plan == nil && waiting.count == 4 && model.note.contains("agent's message"),
              "the owner's own message never borrows another sender's plan")
    }
}
