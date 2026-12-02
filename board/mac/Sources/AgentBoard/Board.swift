import AppKit
import Combine
import Foundation
import SwiftUI

struct TileGroup: Codable, Identifiable, Equatable {
    var id = UUID()
    var name: String
    var members: [String] = []
    var collapsed = false
    /// One level of nesting: a group's sub-groups sit side by side inside it. Sub-groups have none of their own.
    var subgroups: [TileGroup] = []

    init(name: String) { self.name = name }

    /// A field may be missing (a layout saved by an older build); one of the wrong type, a sub-group's included,
    /// fails the group.
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decodeIfPresent(UUID.self, forKey: .id) ?? UUID()
        name = try c.decodeIfPresent(String.self, forKey: .name) ?? "Group"
        members = try c.decodeIfPresent([String].self, forKey: .members) ?? []
        collapsed = try c.decodeIfPresent(Bool.self, forKey: .collapsed) ?? false
        subgroups = try c.decodeIfPresent([TileGroup].self, forKey: .subgroups) ?? []
    }

    var allMembers: [String] { members + subgroups.flatMap { $0.members } }
}

/// Tile arrangement, saved on the Mac only: named groups plus a manual order for everything ungrouped.
struct Layout: Codable, Equatable {
    var groups: [TileGroup] = []
    var order: [String] = []
    var offlineCollapsed = false
    var worktreesCollapsed = false
    /// Why groups in the file were left out when it was read (Layout.load); never saved.
    var unreadGroups: [String] = []

    enum CodingKeys: String, CodingKey { case groups, order, offlineCollapsed, worktreesCollapsed }

    init() {}

    /// A field may be missing (a layout saved by an older build). A group that does not decode is left out and named
    /// in `unreadGroups`; any other field of the wrong type fails the whole file.
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        var unread: [String] = []
        groups = c.lossyArray(TileGroup.self, forKey: .groups, failures: &unread)
        unreadGroups = unread
        order = try c.decodeIfPresent([String].self, forKey: .order) ?? []
        offlineCollapsed = try c.decodeIfPresent(Bool.self, forKey: .offlineCollapsed) ?? false
        worktreesCollapsed = try c.decodeIfPresent(Bool.self, forKey: .worktreesCollapsed) ?? false
    }

    static var url: URL {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("AgentBoard", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)   // save(to:) reports a failure
        return dir.appendingPathComponent("layout.json")
    }

    /// The layout saved in `file`, and what is wrong with the file when it cannot be used as it is: no file is an
    /// empty layout and nil; a file that cannot be read or decoded is an empty layout and the error; a file with
    /// groups that do not decode is the rest of it and an error naming them. Reads `file`.
    static func load(_ file: URL) -> (Layout, String?) {
        guard FileManager.default.fileExists(atPath: file.path) else { return (Layout(), nil) }
        do {
            let l = try JSONDecoder().decode(Layout.self, from: Data(contentsOf: file))
            guard let first = l.unreadGroups.first else { return (l, nil) }
            let n = l.unreadGroups.count
            return (l, "\(n) group\(n == 1 ? "" : "s") in \(file.path) not understood: \(first)")
        } catch {
            return (Layout(), "\(file.path) can't be used: \(describeDecodeError(error))")
        }
    }

    /// Write it to `file`, replacing the file in one step. Throws when it cannot be encoded or written.
    func save(to file: URL) throws {
        try JSONEncoder().encode(self).write(to: file, options: .atomic)
    }

    /// Change every list of tiles: Ungrouped's order, and each group's and sub-group's members.
    private mutating func eachList(_ change: (inout [String]) -> Void) {
        change(&order)
        for i in groups.indices {
            change(&groups[i].members)
            for j in groups[i].subgroups.indices { change(&groups[i].subgroups[j].members) }
        }
    }

    mutating func remove(_ id: String) {
        eachList { $0.removeAll { $0 == id } }
    }

    /// A tile carrying on earlier sessions (`earlier`, the nearest first: a handoff between Claude Code and Codex
    /// starts a new session) takes the place of the nearest one the layout holds, in its group, sub-group or
    /// Ungrouped's order, unless a group holds the tile already; the earlier sessions then leave the layout.
    mutating func carryOn(_ id: String, from earlier: [String]) {
        let held = earlier.filter { order.contains($0) || group(of: $0) != nil }
        guard let nearest = held.first else { return }
        if group(of: id) == nil {
            order.removeAll { $0 == id }
            eachList { tiles in tiles = tiles.map { $0 == nearest ? id : $0 } }
        }
        held.forEach { remove($0) }
    }

    /// The innermost group (or sub-group) holding a tile.
    func group(of id: String) -> UUID? {
        for g in groups {
            if let sub = g.subgroups.first(where: { $0.members.contains(id) }) { return sub.id }
            if g.members.contains(id) { return g.id }
        }
        return nil
    }

    /// (top-level index, sub-group index or nil) of a group id, wherever it is.
    func locate(_ gid: UUID) -> (Int, Int?)? {
        for (i, g) in groups.enumerated() {
            if g.id == gid { return (i, nil) }
            if let j = g.subgroups.firstIndex(where: { $0.id == gid }) { return (i, j) }
        }
        return nil
    }

    func parent(of gid: UUID) -> UUID? {
        guard let (i, j) = locate(gid), j != nil else { return nil }
        return groups[i].id
    }

    func find(_ gid: UUID) -> TileGroup? {
        guard let (i, j) = locate(gid) else { return nil }
        return j.map { groups[i].subgroups[$0] } ?? groups[i]
    }

    /// Change one group or sub-group in place.
    mutating func update(_ gid: UUID, _ change: (inout TileGroup) -> Void) {
        guard let (i, j) = locate(gid) else { return }
        if let j = j { change(&groups[i].subgroups[j]) } else { change(&groups[i]) }
    }

    /// Take a group or sub-group out of the layout (its tiles go with it).
    mutating func extract(_ gid: UUID) -> TileGroup? {
        guard let (i, j) = locate(gid) else { return nil }
        if let j = j { return groups[i].subgroups.remove(at: j) }
        return groups.remove(at: i)
    }
}

enum SectionKind { case group, subgroup, ungrouped, offline }

struct BoardSection: Identifiable {
    var id: String
    var title: String
    var kind: SectionKind
    var groupID: UUID?
    var agents: [Agent]
    var collapsed: Bool
    var subsections: [BoardSection] = []
}

/// An open "Change agent" / "Change model/effort" sheet.
struct SwitchSession: Identifiable {
    let id = UUID()
    let agent: Agent
    let modelOnly: Bool
}

/// The sheet open over the board; there is at most one.
enum BoardSheet: Identifiable {
    case restart, sent, time, phone, keyring
    case switching(SwitchSession)
    case chats(String?)          // the chat to open first
    case newChat(String?)        // an agent to put in it
    case usage(target: String, window: String, title: String)    // where a plan window's allowance went

    var id: String {
        switch self {
        case .restart: return "restart"
        case .sent: return "sent"
        case .time: return "time"
        case .phone: return "phone"
        case .keyring: return "keyring"
        case .switching(let s): return "switch " + s.id.uuidString
        case .chats: return "chats"
        case .newChat: return "new chat"
        case .usage(let t, let w, _): return "usage " + t + " " + w
        }
    }
}

enum Tab: String, CaseIterable, Identifiable {
    case board = "Board", overview = "Overview", mail = "Mail"
    var id: String { rawValue }
}

/// The desktop's CPU, memory, disk and GPU meters. They change every 5 s, so only the top bar's meters watch
/// them; on the board model they would redraw every tile.
@MainActor
final class Meters: ObservableObject {
    @Published var metrics: Metrics?
}

@MainActor
final class BoardModel: ObservableObject {
    @Published var snapshot: Snapshot?
    let meters = Meters()
    var metrics: Metrics? { meters.metrics }
    /// The Mail tab's state. Only the tab watches it, so its polls and typing redraw nothing on the board.
    let mail: MailModel
    @Published var usage: UsageInfo?
    @Published var link: LinkState = .connecting
    /// When the last line came. Not published (it changes with every line); the clock's redraw shows it.
    var lastMessage: Date?
    @Published var collectorError: String?
    @Published var selectedID: String?
    @Published var tab: Tab = .board
    @Published var layout: Layout
    @Published var now = Date()
    @Published var toast: String?
    @Published var usageRefreshing = false
    @Published var updateAvailable = false
    /// What the pointer is over in the top bar (usage window, meter), shown in the footer: tooltips don't
    /// reliably appear inside the top bar's scroll view.
    @Published var hoverInfo: String?
    @Published var sheet: BoardSheet?
    /// Why the saved layout file can't be used as it is (Layout.load). While set, layout changes are neither saved
    /// nor sent to the desktop, until the owner picks in the top bar's LayoutProblemChip.
    @Published var layoutProblem: String?
    /// What stopped the last screen-time upload (ScreenTime.swift), shown on the Time sheet; nil when it went through.
    @Published var screenError: String?
    @Published var zoom: CGFloat = {
        let z = UserDefaults.standard.double(forKey: "zoom")
        return z > 0 ? CGFloat(z) : 1
    }()

    let stream = StreamLink()
    private var clock: Timer?
    /// Stream messages that came while a dialog was open: the newest of each kind, oldest first (see handle).
    private var held: [StreamMessage] = []
    /// Whether the board window is on screen (AppDelegate sets it from the window's occlusion state). While it
    /// isn't, the clock stops: only the menu bar's counts are showing, and they come with snapshots.
    var windowVisible = true {
        didSet {
            if windowVisible && !oldValue { now = Date() }
            mail.windowVisible = windowVisible
        }
    }
    /// Notifications for what turns red (the app sets it; renders and probes have none).
    var alerts: Alerts?
    private var lastLive = Date()
    private var toastTimer: Timer?

    /// false for offscreen renders, which must never overwrite the saved layout
    let persist: Bool

    /// `mail`: the Mail tab's model; nil makes the app's, which asks the desktop and, when `persist`, keeps drafts on
    /// the desktop with this Mac's copy, else in a folder of this run's own and nowhere else.
    init(layout: Layout, persist: Bool, mail: MailModel? = nil) {
        self.layout = layout
        self.persist = persist
        self.mail = mail ?? MailModel(draftsFolder: persist ? MailDrafts.appFolder : MailDrafts.scratchFolder(),
                                      syncDrafts: persist)
    }

    /// The app's board, on the layout saved on this Mac (Layout.load of Layout.url).
    static func saved() -> BoardModel {
        let (layout, problem) = Layout.load(Layout.url)
        let model = BoardModel(layout: layout, persist: true)
        model.layoutProblem = problem
        return model
    }

    func connect() {
        stream.onMessage = { [weak self] msg in self?.handle(msg) }
        stream.onState = { [weak self] s in if self?.link != s { self?.link = s } }
        Actions.stream = stream
        stream.start()
        let tick = Timer(timeInterval: 2, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self = self, Dialogs.openCount == 0 else { return }
                self.catchUp()
                if self.windowVisible { self.now = Date() }
                self.checkRed()                         // the link counts as red after 5 minutes down
            }
        }
        tick.tolerance = 0.5
        RunLoop.main.add(tick, forMode: .default)
        clock = tick
    }

    /// While a dialog is open the board takes no updates. A snapshot (every 3 s while agents work), metrics (every
    /// 5 s) and the clock (every 2 s) each redraw every tile on the main thread, and typing in a dialog's text box
    /// would lag behind them. The newest line of each type is applied once the dialog closes.
    func handle(_ msg: StreamMessage) {
        if Dialogs.openCount > 0 {
            held.removeAll { $0.kind == msg.kind }
            held.append(msg)
            return
        }
        catchUp()
        take(msg)
    }

    private func catchUp() {
        let msgs = held
        held = []
        for m in msgs { take(m) }
    }

    /// Every assignment to a published property redraws every view watching the model, even an equal value, so
    /// only what changed is assigned.
    private func take(_ msg: StreamMessage) {
        lastMessage = Date()
        lastLive = Date()
        if link != .live { link = .live }
        defer { checkRed() }
        switch msg {
        case .snapshot(let snap):
            apply(snap)
            if collectorError != nil { collectorError = nil }
        case .notUnderstood(let why):
            collectorError = why
        case .metrics(let m):
            if let mm = m.metrics { meters.metrics = mm }
            if let u = m.usage { setUsage(u) }
        case .error(let e):
            if collectorError != e { collectorError = e }
        case .other:
            break
        }
    }

    /// Anything newly red on the board becomes a notification (Alerts).
    func checkRed() {
        guard let alerts = alerts else { return }
        alerts.update(RedRules.items(snapshot: snapshot, usage: usage, link: link,
                                     downFor: link == .live ? 0 : Date().timeIntervalSince(lastLive)))
    }

    private func setUsage(_ u: UsageInfo) {
        if usage != u { usage = u }
        if usageRefreshing { usageRefreshing = false }
    }

    func apply(_ snap: Snapshot) {
        snapshot = snap
        mail.account = snap.owner
        if let m = snap.metrics { meters.metrics = m }
        if let u = snap.usage { setUsage(u) }
        var l = layout
        for a in snap.agents { l.carryOn(a.id, from: a.previous ?? []) }
        for a in snap.agents where a.agentState != .offline && !l.order.contains(a.id) && l.group(of: a.id) == nil {
            l.order.append(a.id)
        }
        if l.order.count > 400 { l.order = Array(l.order.suffix(300)) }
        if l != layout { commit(l) }
        if persist && layoutProblem == nil && groupsSent == nil { syncGroups() }   // once per connection: the desktop may have restarted
        if let sel = selectedID, !snap.agents.contains(where: { $0.id == sel }),
           !snap.worktrees.contains(where: { $0.id == sel }) { selectedID = nil }
    }

    // MARK: derived

    var agents: [Agent] { snapshot?.agents ?? [] }
    /// The agents at work now, each with its tile's state (AgentState.foremost, of its tiles if it has several): the
    /// Mail tab dots their threads in that tile's colour (MailRules.working).
    var workingAgents: [AgentKey: AgentState] {
        Dictionary(grouping: agents, by: \.key).compactMapValues { AgentState.foremost($0.map(\.agentState)) }
    }
    var selected: Agent? { agents.first { $0.id == selectedID } }
    var freeWorktrees: [FreeWorktree] { snapshot?.worktrees ?? [] }
    var selectedWorktree: FreeWorktree? { freeWorktrees.first { $0.id == selectedID } }

    /// Fold or unfold one of the board's fixed sections (the worktrees with no agent).
    func toggle(_ collapsed: WritableKeyPath<Layout, Bool>) {
        var l = layout
        l[keyPath: collapsed].toggle()
        commit(l)
    }

    func count(_ s: AgentState) -> Int { agents.filter { $0.agentState == s }.count }

    /// summary counts; JSONDecoder's snake-case strategy may or may not have touched dictionary keys
    func summary(_ key: String) -> Int {
        let s = snapshot?.summary ?? [:]
        return s[key] ?? s[key.replacingOccurrences(of: "_", with: "")] ?? 0
    }

    var sections: [BoardSection] {
        let byID = Dictionary(agents.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
        var placed = Set<String>()
        var out: [BoardSection] = []
        for g in layout.groups {
            placed.formUnion(g.allMembers)
            let subs = g.subgroups.map {
                BoardSection(id: $0.id.uuidString, title: $0.name, kind: .subgroup, groupID: $0.id,
                             agents: $0.members.compactMap { byID[$0] }, collapsed: $0.collapsed)
            }
            out.append(BoardSection(id: g.id.uuidString, title: g.name, kind: .group, groupID: g.id,
                                    agents: g.members.compactMap { byID[$0] }, collapsed: g.collapsed, subsections: subs))
        }
        let rest = agents.filter { !placed.contains($0.id) }
        let rank = Dictionary(layout.order.enumerated().map { ($1, $0) }, uniquingKeysWith: { a, _ in a })
        let live = rest.filter { $0.agentState != .offline }
            .enumerated()
            .sorted { (rank[$0.element.id] ?? Int.max, $0.offset) < (rank[$1.element.id] ?? Int.max, $1.offset) }
            .map { $0.element }
        out.append(BoardSection(id: "ungrouped", title: layout.groups.isEmpty ? "Agents" : "Ungrouped",
                                kind: .ungrouped, groupID: nil, agents: live, collapsed: false))
        let offline = rest.filter { $0.agentState == .offline }
        if !offline.isEmpty {
            out.append(BoardSection(id: "offline", title: "Offline", kind: .offline, groupID: nil,
                                    agents: offline, collapsed: layout.offlineCollapsed))
        }
        return out
    }

    // MARK: layout edits (drag and drop, groups)

    func move(_ id: String, before target: String) {
        guard id != target else { return }
        var l = layout
        l.remove(id)
        if let gid = l.group(of: target) {
            l.update(gid) { g in g.members.insert(id, at: g.members.firstIndex(of: target) ?? g.members.count) }
        } else {
            let idx = l.order.firstIndex(of: target) ?? l.order.count
            l.order.insert(id, at: idx)
        }
        commit(l)
    }

    func move(_ id: String, toGroup gid: UUID?) {
        var l = layout
        l.remove(id)
        if let gid = gid, l.locate(gid) != nil {
            l.update(gid) { $0.members.append(id) }
        } else {
            l.order.append(id)
        }
        commit(l)
    }

    /// A new top-level group, or (with `parent`) a sub-group inside that group; optionally with a tile in it.
    @discardableResult
    func newGroup(name: String? = nil, with id: String? = nil, parent: UUID? = nil) -> UUID {
        var l = layout
        let host = parent.flatMap { l.find($0) }
        var g = TileGroup(name: name ?? (host.map { "Sub-group \($0.subgroups.count + 1)" } ?? "Group \(l.groups.count + 1)"))
        if let id = id { l.remove(id); g.members = [id] }
        if let p = parent, let (i, j) = l.locate(p), j == nil {
            l.groups[i].subgroups.append(g)
        } else {
            l.groups.append(g)
        }
        commit(l)
        return g.id
    }

    func renameGroup(_ gid: UUID, to name: String) {
        guard !name.isEmpty else { return }
        var l = layout
        l.update(gid) { $0.name = name }
        commit(l)
    }

    /// Delete a group: its tiles (and a top-level group's sub-groups' tiles) go to the parent, or to Ungrouped.
    func deleteGroup(_ gid: UUID) {
        var l = layout
        let parent = l.parent(of: gid)
        guard let g = l.extract(gid) else { return }
        if let p = parent {
            l.update(p) { $0.members.append(contentsOf: g.members) }
        } else {
            l.order.append(contentsOf: g.allMembers)
        }
        commit(l)
    }

    func toggleCollapsed(_ section: BoardSection) {
        var l = layout
        if section.kind == .offline {
            l.offlineCollapsed.toggle()
        } else if let gid = section.groupID {
            l.update(gid) { $0.collapsed.toggle() }
        }
        commit(l)
    }

    /// Drag a group's or sub-group's name onto another: it goes just before that one, at that one's level.
    /// A group with sub-groups of its own can't become a sub-group (one level only).
    func moveGroup(_ gid: UUID, before target: UUID?) {
        guard gid != target else { return }
        var l = layout
        let targetParent = target.flatMap { l.parent(of: $0) }
        if targetParent != nil, let g = l.find(gid), !g.subgroups.isEmpty {
            show("A group with sub-groups can't become a sub-group.")
            return
        }
        if targetParent == gid { return }
        guard let g = l.extract(gid) else { return }
        if let p = targetParent, let (pi, _) = l.locate(p) {
            let ti = l.groups[pi].subgroups.firstIndex { $0.id == target } ?? l.groups[pi].subgroups.count
            l.groups[pi].subgroups.insert(g, at: ti)
        } else {
            let ti = target.flatMap { t in l.groups.firstIndex { $0.id == t } } ?? l.groups.count
            l.groups.insert(g, at: ti)
        }
        commit(l)
    }

    /// Make a group (or another group's sub-group) a sub-group of `parent`, at the end.
    func moveGroup(_ gid: UUID, into parent: UUID) {
        guard gid != parent, isTopLevel(parent) else { return }
        var l = layout
        if let g = l.find(gid), !g.subgroups.isEmpty {
            show("A group with sub-groups can't become a sub-group.")
            return
        }
        guard let g = l.extract(gid), let (pi, _) = l.locate(parent) else { return }
        l.groups[pi].subgroups.append(g)
        commit(l)
    }

    /// A sub-group becomes a top-level group, just after its parent.
    func promoteGroup(_ gid: UUID) {
        var l = layout
        guard let p = l.parent(of: gid), let g = l.extract(gid), let (pi, _) = l.locate(p) else { return }
        l.groups.insert(g, at: pi + 1)
        commit(l)
    }

    private func isTopLevel(_ gid: UUID) -> Bool {
        if let (_, j) = layout.locate(gid) { return j == nil }
        return false
    }

    /// Payloads are tile ids, or "group:UUID" for a group or sub-group name.
    static func groupPayload(_ s: String) -> UUID? {
        s.hasPrefix("group:") ? UUID(uuidString: String(s.dropFirst(6))) : nil
    }

    /// Move a group up/down (or a sub-group left/right) within its own level.
    func moveGroup(_ gid: UUID, by delta: Int) {
        var l = layout
        guard let (i, j) = l.locate(gid) else { return }
        if let j = j {
            let nj = max(0, min(l.groups[i].subgroups.count - 1, j + delta))
            let g = l.groups[i].subgroups.remove(at: j)
            l.groups[i].subgroups.insert(g, at: nj)
        } else {
            let ni = max(0, min(l.groups.count - 1, i + delta))
            let g = l.groups.remove(at: i)
            l.groups.insert(g, at: ni)
        }
        commit(l)
    }

    private func commit(_ l: Layout) {
        layout = l
        guard persist, layoutProblem == nil else { return }
        do {
            try l.save(to: Layout.url)
        } catch {
            show("Layout not saved: \(error.localizedDescription)")
        }
        syncGroups()
    }

    /// The owner's answer to a layout file that can't be used: save the layout the board shows over it, and send its
    /// groups to the desktop.
    func replaceUnreadableLayout() {
        layoutProblem = nil
        commit(layout)
    }

    /// Read the layout file again (after the owner has mended it); its groups go to the desktop once it reads cleanly.
    func reloadLayout() {
        let (l, problem) = Layout.load(Layout.url)
        layout = l
        layoutProblem = problem
        if persist && problem == nil { syncGroups() }
    }

    // MARK: groups on the desktop (the Time page splits by group, and each sub-group has a group chat of its agents;
    // only the Mac knows the layout)

    private var groupsSent: Data?
    private var groupsPending: DispatchWorkItem?

    /// Send the groups to the desktop two seconds after the last change, and only when they differ from what was
    /// last sent. A failed send shows as a toast and is retried at the next change or snapshot. A sub-group goes with
    /// its id, by which the desktop keeps its chat through renames (subchats.py); what the desktop could not do to the
    /// chats shows in the snapshot's problems.
    func syncGroups() {
        let groups: [[String: Any]] = layout.groups.map { g in
            ["name": g.name, "members": g.members,
             "subgroups": g.subgroups.map {
                 ["name": $0.name, "members": $0.members, "id": $0.id.uuidString] as [String: Any]
             }]
        }
        guard let data = try? JSONSerialization.data(withJSONObject: groups, options: [.sortedKeys]),
              data != groupsSent else { return }
        groupsSent = data
        groupsPending?.cancel()
        let work = DispatchWorkItem { [weak self] in
            Actions.runJSON(["action": "groups", "groups": groups]) { obj, err in
                let failed: String? = (obj?["ok"] as? Bool) == true ? nil
                    : ((obj?["error"] as? String) ?? err ?? "no answer from the desktop")
                Task { @MainActor in
                    guard let why = failed else { return }
                    self?.groupsSent = nil
                    self?.show("Sending the groups to the desktop failed: \(why)")
                }
            }
        }
        groupsPending = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 2, execute: work)
    }

    // MARK: zoom

    static let zoomSteps: [CGFloat] = [0.7, 0.8, 0.9, 1.0, 1.1, 1.25, 1.4, 1.6, 1.8, 2.0]

    func zoom(by step: Int) {
        let steps = BoardModel.zoomSteps
        let i = steps.firstIndex { $0 >= zoom - 0.001 } ?? 3
        setZoom(steps[max(0, min(steps.count - 1, i + step))])
    }

    func setZoom(_ z: CGFloat) {
        zoom = z
        if persist { UserDefaults.standard.set(Double(z), forKey: "zoom") }
        show("Zoom \(Int((z * 100).rounded()))%")
    }

    // MARK: actions

    /// ⌘R: reconnect if the link is down, otherwise ask the desktop to read everything again (Collector.refresh), and on
    /// the Mail tab, or with a thread popped out into its own window, the mail list too.
    func refreshAll() {
        if case .live = link {
            stream.send(["cmd": "refresh"])
            if tab == .mail || !mail.popouts.isEmpty { mail.refresh() }
            show("Refreshing…")
        } else {
            reconnect()
            show("Reconnecting…")
        }
    }

    /// Ask the desktop to read the keyring's state again (after an unlock), so the top bar's mark follows in seconds.
    func refreshKeyring() {
        if case .live = link { stream.send(["cmd": "refresh_keyring"]) }
    }

    func refreshUsage() {
        usageRefreshing = true
        stream.send(["cmd": "refresh_usage"])
    }

    func reconnect() { stream.start() }

    /// Start the newly built copy of this app and quit this one (`open` alone would just re-show this one). When the
    /// helper that reopens it can't start, this one stays and a toast says why.
    func relaunch() {
        let bundle = Bundle.main.bundlePath
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", "sleep 0.7; /usr/bin/open \"$0\"", bundle]
        do {
            try p.run()
        } catch {
            show("Relaunch failed: \(error.localizedDescription)")
            return
        }
        NSApplication.shared.terminate(nil)
    }

    func show(_ message: String) {
        toast = message
        toastTimer?.invalidate()
        toastTimer = Timer.scheduledTimer(withTimeInterval: 6, repeats: false) { [weak self] _ in
            Task { @MainActor in self?.toast = nil }
        }
    }

    /// The agent's latest mail to the owner, in the owner's Gmail: the thread itself when the read-check has found it,
    /// else a search for that exact message. Gmail does the rest (images, replying, unread). nil without one in the
    /// last week, and for one the mailroom kept for the Mail tab alone, which Gmail has no copy of.
    func latestMailURL(for a: Agent) -> URL? {
        if a.mail.lastOutKept == true { return nil }
        if let t = a.mail.gmailThread, !t.isEmpty { return Browser.gmail("all/" + t, account: snapshot?.owner) }
        guard let mid = a.mail.lastOutId, !mid.isEmpty else { return nil }
        let q = ("rfc822msgid:" + mid.trimmingCharacters(in: CharacterSet(charactersIn: "<> ")))
            .addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        return Browser.gmail("search/" + q, account: snapshot?.owner)
    }

    /// A double-click on a tile: select it and open its latest mail in the Mail tab. The tile is in the board's window,
    /// so the window is in front already.
    func openFromTile(_ a: Agent) {
        selectedID = a.id
        openInMail(a)
    }

    /// The agent's latest mail to the owner in the Mail tab, in whichever box it is, opened at that mail
    /// (MailModel.reveal). Without one (none in the last week, the board's mail window) or without a mailbox on the
    /// desktop, a toast says so and the tab stays as it is.
    func openInMail(_ a: Agent) {
        guard snapshot?.mailbox != nil else {
            show("The desktop has no mailbox yet, so the Mail tab can't show \(a.display)'s mail.")
            return
        }
        guard let thread = a.mail.lastOutThread, !thread.isEmpty else {
            show(a.mail.lastOut == nil ? "\(a.display) hasn't mailed you in the last week."
                 : "\(a.display)'s latest mail isn't in the Mail tab; right-click the tile to open it in Gmail.")
            return
        }
        tab = .mail
        mail.reveal(thread, at: a.mail.lastOut)
    }

    func openLatestMail(_ a: Agent) {
        guard let url = latestMailURL(for: a) else { show("\(a.display) hasn't emailed you in the last week."); return }
        if let why = Browser.open(url, signedInAs: snapshot?.owner) {
            show("Opened in the default browser, which may be the wrong Google account: \(why)")
        }
    }

    /// A click on a security alert's notification (SecurityAlerts): its thread in the Mail tab, or the tab alone when
    /// the alert names no thread.
    func openSecurityAlert(_ thread: String) {
        tab = .mail
        if !thread.isEmpty { mail.reveal(thread) }
    }

    /// A meeting's join link or calendar page (from its overlay or its notification), in the Chrome profile signed in
    /// to the account that owns its calendar.
    func openMeeting(_ link: AlertLink) {
        guard let url = URL(string: link.url) else { show("The meeting's link isn't one: \(link.url)"); return }
        if let why = Browser.open(url, signedInAs: link.account) {
            show("Opened in the default browser, which may be the wrong Google account: \(why)")
        }
    }

    func attachCommand(for a: Agent) -> String? {
        let host = Settings.host
        if let t = a.tmux, !t.isEmpty {
            return "ssh -t \(host) " + shellQuote("tmux attach -t " + shellQuote("=" + t))
        }
        if a.kind == "bg" && a.cli == "claude", let remote = Kitty.remoteCommand(for: a) {
            return "ssh -t \(host) " + shellQuote(remote)
        }
        return nil
    }
}

extension MailTest {
    /// A tile's Gmail link (BoardModel.latestMailURL): the thread the read check found, else a search for that one
    /// message; none for mail the mailroom kept for the Mail tab alone (last_out_kept), which Gmail has no copy of,
    /// and which the tile still opens in the Mail tab.
    static func gmailLink(_ check: (Bool, String) -> Void) {
        var asked: [String] = []
        let folder = MailDrafts.scratchFolder()
        defer { try? FileManager.default.removeItem(at: folder) }          // this test's own folder
        let board = BoardModel(layout: Layout(), persist: false,
                               mail: MailModel(call: { request, _ in asked.append(request["action"] as? String ?? "?") },
                                               upload: { _, _ in }, ahead: 0, cacheBytes: 0, draftsFolder: folder))
        func mailed(_ name: String, thread: String, _ more: [String: Any]) -> [String: Any] {
            var a = agent(name, name, state: "idle", thread: thread, lastOut: 300)
            a["mail"] = (a["mail"] as? [String: Any] ?? [:]).merging(more) { $1 }
            return a
        }
        guard let snap = snapshot([mailed("found", thread: "18c0ffee", ["last_out_id": "<a@mail.gmail.com>",
                                                                        "gmail_thread": "18c0ffee"]),
                                   mailed("sought", thread: "18c0ffef", ["last_out_id": "<b@mail.gmail.com>"]),
                                   mailed("kept", thread: "L0123456789abcdef",
                                          ["last_out_id": "<177.1.2@agent-mailroom.local>", "last_out_kept": true])],
                                  check) else { return }
        board.apply(snap)
        let tile = Dictionary(uniqueKeysWithValues: board.agents.map { ($0.name, $0) })
        guard let found = tile["found"], let sought = tile["sought"], let kept = tile["kept"] else {
            check(false, "the board has the stand-in agents: \(tile.keys.sorted())")
            return
        }
        let link = board.latestMailURL(for: found)?.absoluteString
        check(link == "https://mail.google.com/mail/u/0/#all/18c0ffee", "a found thread: its Gmail page: \(link ?? "none")")
        let search = board.latestMailURL(for: sought)?.absoluteString
        check(search == "https://mail.google.com/mail/u/0/#search/rfc822msgid%3Ab%40mail%2Egmail%2Ecom",
              "not found yet: a search for the one message: \(search ?? "none")")
        check(kept.mail.lastOutKept == true && found.mail.lastOutKept == nil, "last_out_kept decodes, absent as nil")
        check(board.latestMailURL(for: kept) == nil, "kept for the tab alone: no Gmail link")
        board.openInMail(kept)
        check(board.tab == .mail && board.mail.selected == "L0123456789abcdef" && asked == ["mail_show"],
              "and the tile opens it in the Mail tab: \(board.tab) \(asked)")
    }
}
