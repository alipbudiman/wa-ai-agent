package rulebase

import (
	"context"
	"fmt"
	"log"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	ai_providers_api "github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/ai/api"
	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"github.com/alipbudiman/wa-ai-agent.git/pkg"
	"github.com/alipbudiman/wa-ai-agent.git/skilldev"
	"github.com/sashabaranov/go-openai"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mongodb.org/mongo-driver/v2/bson"
	"google.golang.org/protobuf/proto"
)

func init() {
	capabilityDescription = readCapabilityDescription()
	menuString = CommandString()

	md := skilldev.NewMarkdownWriter()
	md.H1("WhatsApp AI Agent Command Menu").Text("Here are the available commands you can use to interact with the WhatsApp AI Agent:").BulletList(func() []string {
		commands := RegisteredCommands()
		var items []string
		for _, cmd := range commands.All() {
			items = append(items, fmt.Sprintf("%s - %s", cmd.Command, cmd.Description))
		}
		return items
	}())

	if err := md.Save("skills/COMMAND_LISTS.md"); err != nil {
		log.Printf("warning: could not save skills/COMMAND_LISTS.md: %v", err)
	}
}

func readCapabilityDescription() string {
	read_skills := skilldev.ReadSkills("CAPABILITY.md")
	if read_skills == "" {
		return strings.TrimSpace(ai_ability)
	}

	return read_skills
}

func RegisteredCommands() CommandCollection {
	return CommandCollection{
		Help: CommandInfo{
			Name:        "Help",
			Description: "Displays available commands.",
			Command:     "/help",
			Function:    (*Agents).Help,
		},
		PingPong: CommandInfo{
			Name:        "Ping Pong",
			Description: "Responds with 'Pong!' to test connectivity.",
			Command:     "/ping",
			Function:    (*Agents).Ping,
		},
		About: CommandInfo{
			Name:        "About",
			Description: "Shows AI agent architecture and capability overview.",
			Command:     "/about",
			Function:    (*Agents).About,
		},
		GetPendingMessage: CommandInfo{
			Name:        "Get Pending Message",
			Description: "Retrieves the current pending on-hold message for review.",
			Command:     "/message-pending",
			Function:    (*Agents).GetPendingMessage,
		},
		SendPendingMessage: CommandInfo{
			Name:        "Send Pending Message",
			Description: "Sends a pending message on hold to the specified number.",
			Command:     "/send",
			Function:    (*Agents).SendPendingMessageFromAgent,
		},
		UnsendPendingMessage: CommandInfo{
			Name:        "Unsend Pending Message",
			Description: "Cancels and removes the current pending on-hold message.",
			Command:     "/unsend",
			Function:    (*Agents).UnsendPendingMessageFromAgent,
		},
		GetPendingFile: CommandInfo{
			Name:        "Get Pending File",
			Description: "Retrieves the current pending on-hold file for review.",
			Command:     "/file-pending",
			Function:    (*Agents).GetPendingFile,
		},
		SendPendingFile: CommandInfo{
			Name:        "Send Pending File",
			Description: "Sends a pending file on hold to the specified number.",
			Command:     "/file-send",
			Function:    (*Agents).SendPendingFileFromAgent,
		},
		UnsendPendingFile: CommandInfo{
			Name:        "Unsend Pending File",
			Description: "Cancels and removes the current pending on-hold file.",
			Command:     "/file-unsend",
			Function:    (*Agents).UnsendPendingFileFromAgent,
		},
		SelectProvider: CommandInfo{
			Name:        "Select AI Provider",
			Description: "Selects the AI provider to use for responses.",
			Command:     "/select-providers",
			Function:    (*Agents).SelectAIProvider,
		},
		GetContactInfo: CommandInfo{
			Name:        "Get Contact Info",
			Description: "Retrieves information about a specific contact.",
			Command:     "/contact-info",
			Function:    (*Agents).GetContactInfo,
		},
		AgentReply: CommandInfo{
			Name:        "Agent Reply",
			Description: "Initiate a reply query using the AI agent.",
			Command:     "/reply",
			Function:    (*Agents).ReplyAgent,
		},
		AgentResearch: CommandInfo{
			Name:        "Agent Research",
			Description: "Initiate a research query using the AI agent.",
			Command:     "/research",
			Function:    (*Agents).ResearchAgent,
		},
		AgentCode: CommandInfo{
			Name:        "Agent Code",
			Description: "Delegate task direct to Agent Code",
			Command:     "/code",
			Function:    (*Agents).AgentCode,
		},
		AutoReplyAIConfig: CommandInfo{
			Name:        "Auto-Reply AI Config",
			Description: "Configure auto-reply AI settings.",
			Command:     "/auto-reply-config",
			Function:    (*Agents).AutoReplyAIUpdateConfig,
		},
		AIGroupInteractionConfig: CommandInfo{
			Name:        "AI Group Interaction Config",
			Description: "Configure AI group interaction settings.",
			Command:     "/ai-group-interaction-config",
			Function:    (*Agents).AIGroupInteractionUpdateConfig,
		},
		AgentModelConfig: CommandInfo{
			Name:        "Agent Model Config",
			Description: "Configure the AI model used by the agent.",
			Command:     "/agent-model-config",
			Function:    (*Agents).AgentModelUpdateConfig,
		},
		OllamaConfig: CommandInfo{
			Name:        "Ollama Config",
			Description: "Configure Ollama LLM provider settings.",
			Command:     "/ollama-config",
			Function:    (*Agents).OllamaConfig,
		},
		OpenRouterConfig: CommandInfo{
			Name:        "OpenRouter Config",
			Description: "Configure OpenRouter LLM provider settings.",
			Command:     "/openrouter-config",
			Function:    (*Agents).OpenRouterConfig,
		},
		NvidiaConfig: CommandInfo{
			Name:        "Nvidia Config",
			Description: "Configure Nvidia LLM provider settings.",
			Command:     "/nvidia-config",
			Function:    (*Agents).NvidiaConfig,
		},
		AnthropicConfig: CommandInfo{
			Name:        "Anthropic Config",
			Description: "Configure Anthropic LLM provider settings.",
			Command:     "/anthropic-config",
			Function:    (*Agents).AnthropicConfig,
		},
		GoogleConfig: CommandInfo{
			Name:        "Google Config",
			Description: "Configure Google LLM provider settings.",
			Command:     "/google-config",
			Function:    (*Agents).GoogleConfig,
		},
		MinimaxConfig: CommandInfo{
			Name:        "Minimax Config",
			Description: "Configure Minimax LLM provider settings.",
			Command:     "/minimax-config",
			Function:    (*Agents).MinimaxConfig,
		},
		OpenAIConfig: CommandInfo{
			Name:        "OpenAI Config",
			Description: "Configure OpenAI LLM provider settings.",
			Command:     "/openai-config",
			Function:    (*Agents).OpenAIConfig,
		},
		TavilyConfig: CommandInfo{
			Name:        "Tavily Config",
			Description: "Configure Tavily web search settings.",
			Command:     "/tavily-config",
			Function:    (*Agents).TavilyConfig,
		},
		LangSmithConfig: CommandInfo{
			Name:        "LangSmith Config",
			Description: "Configure LangSmith tracing settings.",
			Command:     "/langsmith-config",
			Function:    (*Agents).LangSmithConfig,
		},
		GinServerConfig: CommandInfo{
			Name:        "Gin Server Config",
			Description: "Configure Gin server integration settings.",
			Command:     "/gin-server-config",
			Function:    (*Agents).GinServerConfig,
		},
		ShowAllContacts: CommandInfo{
			Name:        "Show All Contacts",
			Description: "Displays a list of all contacts.",
			Command:     "/show-contacts",
			Function:    (*Agents).ShowAllContacts,
		},
		ShowAgentScore: CommandInfo{
			Name:        "Show Agent Score",
			Description: "Displays the agent's performance score based on defined criteria.",
			Command:     "/show-agent-score",
			Function:    (*Agents).ShowAgentScore,
		},
		BotNotifConfig: CommandInfo{
			Name:        "Bot Notification Mode",
			Description: "Configure process notification mode: message, reaction, or off.",
			Command:     "/bot-notif",
			Function:    (*Agents).BotNotifConfig,
		},
		StickerModeConfig: CommandInfo{
			Name:        "Sticker Mode Config",
			Description: "Enable or disable Sticker CRUD & context memory (default off).",
			Command:     "/sticker-mode",
			Function:    (*Agents).StickerModeConfig,
		},
		GifModeConfig: CommandInfo{
			Name:        "GIF Mode Config",
			Description: "Enable or disable GIF playback & context memory (default off).",
			Command:     "/gif-mode",
			Function:    (*Agents).GifModeConfig,
		},
		ViewOnceModeConfig: CommandInfo{
			Name:        "View-Once Mode Config",
			Description: "Enable or disable View-Once media feature (default off).",
			Command:     "/viewonce-mode",
			Function:    (*Agents).ViewOnceModeConfig,
		},
		STTModeConfig: CommandInfo{
			Name:        "STT Mode Config",
			Description: "Switch Voice Note audio-to-text engine between local and api.",
			Command:     "/stt-mode",
			Function:    (*Agents).STTModeConfig,
		},
		OCRModeConfig: CommandInfo{
			Name:        "OCR Mode Config",
			Description: "Switch Image OCR/Vision engine between local and api.",
			Command:     "/ocr-mode",
			Function:    (*Agents).OCRModeConfig,
		},
		GetProfilePict: CommandInfo{
			Name:        "Get Profile Picture",
			Description: "Fetch profile picture of a WhatsApp user or group.",
			Command:     "/getpict",
			Function:    (*Agents).GetProfilePict,
		},
		CheckWhatsAppNumber: CommandInfo{
			Name:        "Check WhatsApp Number",
			Description: "Verify whether phone number(s) are registered on WhatsApp.",
			Command:     "/checkwa",
			Function:    (*Agents).CheckWhatsAppNumber,
		},
		GetUserDetail: CommandInfo{
			Name:        "Get User Detail",
			Description: "Fetch detailed WhatsApp profile/status info for a user.",
			Command:     "/userinfo",
			Function:    (*Agents).GetUserDetail,
		},
		ListGroupsCmd: CommandInfo{
			Name:        "List Joined Groups",
			Description: "List all joined WhatsApp groups and communities.",
			Command:     "/groups",
			Function:    (*Agents).ListGroupsCmd,
		},
		GroupInfoCmd: CommandInfo{
			Name:        "Group Info",
			Description: "Show group metadata, members, and policy.",
			Command:     "/group-info",
			Function:    (*Agents).GroupInfoCmd,
		},
		LeaveGroupCmd: CommandInfo{
			Name:        "Leave Group",
			Description: "Leave current group or select by index/JID from /groups.",
			Command:     "/leave-group",
			Function:    (*Agents).LeaveGroupCmd,
		},
		KickMemberCmd: CommandInfo{
			Name:        "Kick Member",
			Description: "Remove mentioned/specified member(s) from the group.",
			Command:     "/kick",
			Function:    (*Agents).KickMemberCmd,
		},
		AddMemberCmd: CommandInfo{
			Name:        "Add Member",
			Description: "Add phone number(s) to the current group.",
			Command:     "/add",
			Function:    (*Agents).AddMemberCmd,
		},
		PromoteMemberCmd: CommandInfo{
			Name:        "Promote Member",
			Description: "Promote member(s) to group admin.",
			Command:     "/promote",
			Function:    (*Agents).PromoteMemberCmd,
		},
		DemoteMemberCmd: CommandInfo{
			Name:        "Demote Member",
			Description: "Demote group admin(s) to regular member.",
			Command:     "/demote",
			Function:    (*Agents).DemoteMemberCmd,
		},
		GroupNameCmd: CommandInfo{
			Name:        "Set Group Name",
			Description: "Change the current group's name.",
			Command:     "/group-name",
			Function:    (*Agents).GroupNameCmd,
		},
		GroupTopicCmd: CommandInfo{
			Name:        "Set Group Topic",
			Description: "Change the current group's description/topic.",
			Command:     "/group-topic",
			Function:    (*Agents).GroupTopicCmd,
		},
		GroupAnnounceCmd: CommandInfo{
			Name:        "Group Announce Mode",
			Description: "Toggle announce-only messaging mode (on/off).",
			Command:     "/group-announce",
			Function:    (*Agents).GroupAnnounceCmd,
		},
		GroupLockCmd: CommandInfo{
			Name:        "Group Lock Info",
			Description: "Toggle admin-only group info editing (on/off).",
			Command:     "/group-lock",
			Function:    (*Agents).GroupLockCmd,
		},
		GroupLinkCmd: CommandInfo{
			Name:        "Group Invite Link",
			Description: "Get or reset the group invite link.",
			Command:     "/group-link",
			Function:    (*Agents).GroupLinkCmd,
		},
		JoinLinkCmd: CommandInfo{
			Name:        "Join Group by Link",
			Description: "Join a WhatsApp group using an invite link.",
			Command:     "/join-link",
			Function:    (*Agents).JoinLinkCmd,
		},
		AntiLinkCmd: CommandInfo{
			Name:        "Anti-Link Moderation",
			Description: "Toggle auto-revoke for WhatsApp invite links in group (on/off).",
			Command:     "/antilink",
			Function:    (*Agents).AntiLinkCmd,
		},
		TimeoutMemberCmd: CommandInfo{
			Name:        "Timeout Member",
			Description: "Auto-delete a member's messages for a duration (e.g. 10m, 1h).",
			Command:     "/timeout",
			Function:    (*Agents).TimeoutMemberCmd,
		},
		UntimeoutMemberCmd: CommandInfo{
			Name:        "Untimeout Member",
			Description: "Remove timeout for a member or 'all'.",
			Command:     "/untimeout",
			Function:    (*Agents).UntimeoutMemberCmd,
		},
		TagAllCmd: CommandInfo{
			Name:        "Tag All Members",
			Description: "Mention all members of the current group.",
			Command:     "/tagall",
			Function:    (*Agents).TagAllCmd,
		},
		BlockContactCmd: CommandInfo{
			Name:        "Block Contact",
			Description: "Block a WhatsApp number or JID.",
			Command:     "/block",
			Function:    (*Agents).BlockContactCmd,
		},
		UnblockContactCmd: CommandInfo{
			Name:        "Unblock Contact",
			Description: "Unblock a WhatsApp number or JID.",
			Command:     "/unblock",
			Function:    (*Agents).UnblockContactCmd,
		},
		MuteChatCmd: CommandInfo{
			Name:        "Mute Chat",
			Description: "Mute or unmute notifications for this chat.",
			Command:     "/mute",
			Function:    (*Agents).MuteChatCmd,
		},
		GroupHITLCmd: CommandInfo{
			Name:        "Group HITL Mode",
			Description: "Switch group member/settings confirmation mode (auto|manual).",
			Command:     "/group-hitl",
			Function:    (*Agents).GroupHITLCmd,
		},
		GroupMemoryConfigCmd: CommandInfo{
			Name:        "Group Event Memory",
			Description: "Enable or disable opt-in group event memory for this group (on|off).",
			Command:     "/group-memory",
			Function:    (*Agents).GroupMemoryConfigCmd,
		},
		GroupEventsListCmd: CommandInfo{
			Name:        "Group Events Log",
			Description: "Show recent recorded group events (joins, leaves, promotions, changes).",
			Command:     "/group-events",
			Function:    (*Agents).GroupEventsListCmd,
		},
		AntiUnsendConfigCmd: CommandInfo{
			Name:        "Anti-Unsend Memory",
			Description: "Enable or disable opt-in anti-unsend tracking for this group (on|off).",
			Command:     "/anti-unsend",
			Function:    (*Agents).AntiUnsendConfigCmd,
		},
		RevokedLogCmd: CommandInfo{
			Name:        "Revoked Messages Log",
			Description: "Show recently deleted/unsent messages captured in this group.",
			Command:     "/revoked-log",
			Function:    (*Agents).RevokedLogCmd,
		},
		PollCmd: CommandInfo{
			Name:        "Create Poll",
			Description: "Create a native WhatsApp Poll (/poll question | opt1,opt2).",
			Command:     "/poll",
			Function:    (*Agents).PollCmd,
		},
		GrillUsCmd: CommandInfo{
			Name:        "Grill-Us Group Poll",
			Description: "Start an interactive grill-us consensus/approval poll in group.",
			Command:     "/grill-us",
			Function:    (*Agents).GrillUsCmd,
		},
		ApprovePollCmd: CommandInfo{
			Name:        "Approve Poll",
			Description: "Fast-track approve or schedule delayed approve (e.g. /approve dalam 5 menit).",
			Command:     "/approve",
			Function:    (*Agents).ApprovePollCmd,
		},
		VetoPollCmd: CommandInfo{
			Name:        "Veto Poll",
			Description: "Veto/cancel the active poll or delayed auto-approval in this chat.",
			Command:     "/veto",
			Function:    (*Agents).VetoPollCmd,
		},
		JodohGameCmd: CommandInfo{
			Name:        "Game Jodoh",
			Description: "Pair two group members and generate a local matchmaker card.",
			Command:     "/jodoh",
			Function:    (*Agents).JodohGameCmd,
		},
		SayaMiripGameCmd: CommandInfo{
			Name:        "Game Saya Mirip",
			Description: "Find which animal looks like you with a local scanner card.",
			Command:     "/saya-mirip",
			Function:    (*Agents).SayaMiripGameCmd,
		},
		DiaMiripGameCmd: CommandInfo{
			Name:        "Game Dia Mirip",
			Description: "Find which animal looks like a mentioned/replied user.",
			Command:     "/dia-mirip",
			Function:    (*Agents).DiaMiripGameCmd,
		},
		TebakGambarGameCmd: CommandInfo{
			Name:        "Game Tebak Gambar",
			Description: "Play local Tebak Gambar rebus puzzle (start|jawab|hint|stop|top).",
			Command:     "/tebak-gambar",
			Function:    (*Agents).TebakGambarGameCmd,
		},
		GachaCardGameCmd: CommandInfo{
			Name:        "Game Gacha Card",
			Description: "Draw a collectible rarity-tiered Gacha Card.",
			Command:     "/gacha-card",
			Function:    (*Agents).GachaCardGameCmd,
		},
		MyGachaGameCmd: CommandInfo{
			Name:        "My Gacha Inventory",
			Description: "View your collected Gacha Cards.",
			Command:     "/my-gacha",
			Function:    (*Agents).MyGachaGameCmd,
		},
		MinesweeperGameCmd: CommandInfo{
			Name:        "Game Minesweeper",
			Description: "Play interactive emoji-grid Minesweeper (start|open r c|flag r c|status|stop).",
			Command:     "/minesweeper",
			Function:    (*Agents).MinesweeperGameCmd,
		},
		ListPeerRelaysCmd: CommandInfo{
			Name:        "List Peer Relays",
			Description: "List active peer-to-peer message relay sessions (sender <-> receiver).",
			Command:     "/relays",
			Function:    (*Agents).ListPeerRelaysCmd,
		},
		ClosePeerRelayCmd: CommandInfo{
			Name:        "Close Peer Relay",
			Description: "Close an active peer-to-peer relay session (/relay-close <id|number|all>).",
			Command:     "/relay-close",
			Function:    (*Agents).ClosePeerRelayCmd,
		},
	}
}

func (c CommandCollection) All() []CommandInfo {
	return []CommandInfo{
		c.Help,
		c.PingPong,
		c.About,
		c.GetPendingMessage,
		c.SendPendingMessage,
		c.UnsendPendingMessage,
		c.GetPendingFile,
		c.SendPendingFile,
		c.UnsendPendingFile,
		c.SelectProvider,
		c.GetContactInfo,
		c.AgentCode,
		c.AgentResearch,
		c.AgentReply,
		c.AutoReplyAIConfig,
		c.AIGroupInteractionConfig,
		c.AgentModelConfig,
		c.OllamaConfig,
		c.OpenRouterConfig,
		c.NvidiaConfig,
		c.AnthropicConfig,
		c.GoogleConfig,
		c.MinimaxConfig,
		c.OpenAIConfig,
		c.TavilyConfig,
		c.LangSmithConfig,
		c.GinServerConfig,
		c.ShowAllContacts,
		c.ShowAgentScore,
		c.BotNotifConfig,
		c.StickerModeConfig,
		c.GifModeConfig,
		c.ViewOnceModeConfig,
		c.STTModeConfig,
		c.OCRModeConfig,
		c.GetProfilePict,
		c.CheckWhatsAppNumber,
		c.GetUserDetail,
		c.ListGroupsCmd,
		c.GroupInfoCmd,
		c.LeaveGroupCmd,
		c.KickMemberCmd,
		c.AddMemberCmd,
		c.PromoteMemberCmd,
		c.DemoteMemberCmd,
		c.GroupNameCmd,
		c.GroupTopicCmd,
		c.GroupAnnounceCmd,
		c.GroupLockCmd,
		c.GroupLinkCmd,
		c.JoinLinkCmd,
		c.AntiLinkCmd,
		c.TimeoutMemberCmd,
		c.UntimeoutMemberCmd,
		c.TagAllCmd,
		c.BlockContactCmd,
		c.UnblockContactCmd,
		c.MuteChatCmd,
		c.GroupHITLCmd,
		c.GroupMemoryConfigCmd,
		c.GroupEventsListCmd,
		c.AntiUnsendConfigCmd,
		c.RevokedLogCmd,
		c.PollCmd,
		c.GrillUsCmd,
		c.ApprovePollCmd,
		c.VetoPollCmd,
		c.JodohGameCmd,
		c.SayaMiripGameCmd,
		c.DiaMiripGameCmd,
		c.TebakGambarGameCmd,
		c.GachaCardGameCmd,
		c.MyGachaGameCmd,
		c.MinesweeperGameCmd,
		c.ListPeerRelaysCmd,
		c.ClosePeerRelayCmd,
	}
}

func CommandString() string {
	commands := RegisteredCommands()
	var menuText strings.Builder
	menuText.WriteString("Available Commands:\n")
	for _, cmd := range commands.All() {
		menuText.WriteString(cmd.Command + " - " + cmd.Description + "\n")
	}
	menuText.WriteString("\nUse the command followed by any required parameters to execute.")
	menuText.WriteString("\nExample: /ping")
	return menuText.String()
}

func (h *Agents) Help(args CommandArgs) {
	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(menuString),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}

}

func (h *Agents) Ping(args CommandArgs) {
	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Pong!"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
		return
	}
}

func (h *Agents) About(args CommandArgs) {
	var aboutText strings.Builder
	aboutText.WriteString("I am a WhatsApp AI agent created by Alif Budiman for a thesis project.\n\n")
	aboutText.WriteString("System highlights:\n")
	aboutText.WriteString("- Integrated LLM-based reasoning and response generation.\n")
	aboutText.WriteString("- LangChain/LangGraph agent-flow mechanism for routing, tools, and memory-aware execution.\n")
	aboutText.WriteString("- Multi-API handlers for WhatsApp operations (send message, contact lookup, help menu, broadcast).\n")
	aboutText.WriteString("- Interconnection architecture between Go WhatsApp runtime and Python Brain API for orchestration.\n")
	aboutText.WriteString("- Automation task handler pipelines for repeatable agent workflows.\n")
	aboutText.WriteString("- Cronjob-ready scheduling layer for periodic reminders/checks/notifications.\n")
	aboutText.WriteString("- Trace-friendly workflow observability for debugging and optimization.\n")
	aboutText.WriteString("- Automation Task Handler: Coordinate repeatable workflows (collect, process, and dispatch) with consistent execution flow.\n")
	aboutText.WriteString("- Cronjob Scheduler Integration: Run time-based jobs for reminders, periodic checks, and scheduled notifications.\n")
	aboutText.WriteString("- Multi-API Interconnection: Bridge Go WhatsApp runtime and Python Brain API for modular orchestration.\n")
	aboutText.WriteString("- Multi-Step Workflow Chaining: Combine multiple API operations in sequence (lookup, enrich, summarize, then send).\n")
	aboutText.WriteString("- Observability and Tracing: Track agent thinking and tool execution flow for debugging and performance tuning.\n")

	if capability := strings.TrimSpace(capabilityDescription); capability != "" {
		aboutText.WriteString("\nCapability Snapshot:\n")
		aboutText.WriteString(capability)
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(aboutText.String()),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) pendingCollectionName() string {
	if h != nil && strings.TrimSpace(h.config.App.Manager.TemplateMsgCollectionName) != "" {
		return strings.TrimSpace(h.config.App.Manager.TemplateMsgCollectionName)
	}
	return "tmp_messages"
}

// pendingUserCandidates returns all possible MongoDB `tmp_messages.user` keys for the
// current chat so personal DMs work seamlessly regardless of whether WhatsApp delivered
// the incoming event with a LID JID (@lid) while Brain stored the pending record under
// the resolved phone-number JID (@s.whatsapp.net).
func (h *Agents) pendingUserCandidates(args CommandArgs) []string {
	if args.Evt == nil {
		return nil
	}
	seen := make(map[string]struct{})
	out := make([]string, 0, 6)
	add := func(v string) {
		v = strings.TrimSpace(v)
		if v == "" {
			return
		}
		if _, ok := seen[v]; !ok {
			seen[v] = struct{}{}
			out = append(out, v)
		}
	}

	add(args.Evt.Info.Chat.String())
	add(args.Evt.Info.Chat.ToNonAD().String())
	if args.Evt.Info.Chat.Server != types.GroupServer {
		resolved := h.resolveSender(args.Evt)
		add(resolved.String())
		add(resolved.ToNonAD().String())
		add(resolved.User)
		add(args.Evt.Info.Sender.String())
		add(args.Evt.Info.Sender.ToNonAD().String())
	}
	return out
}

func (h *Agents) pendingLookupFilter(args CommandArgs, parameter string) bson.M {
	candidates := h.pendingUserCandidates(args)
	if len(candidates) <= 1 {
		user := ""
		if len(candidates) == 1 {
			user = candidates[0]
		}
		return bson.M{"user": user, "parameter": parameter}
	}
	return bson.M{"user": bson.M{"$in": candidates}, "parameter": parameter}
}

func (h *Agents) requesterThreadChatJID(args CommandArgs, resolvedSender types.JID) string {
	if args.Evt != nil && args.Evt.Info.Chat.Server == types.GroupServer {
		return args.Evt.Info.Chat.ToNonAD().String()
	}
	if !resolvedSender.IsEmpty() {
		return resolvedSender.ToNonAD().String()
	}
	if args.Evt != nil {
		return args.Evt.Info.Chat.ToNonAD().String()
	}
	return ""
}

func (h *Agents) GetPendingMessage(args CommandArgs) {
	var pending_msg AgentOnHoldMessage
	filter := h.pendingLookupFilter(args, "send_message")
	err := databases.MongoManager.FindOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		filter,
		&pending_msg,
	)
	if err != nil {
		if err == databases.ErrDocumentNotFound {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("No pending messages found."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Error retrieving pending message: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(fmt.Sprintf("Pending message to send to %s:\n\n```\n%s```", pending_msg.PendingNumber, pending_msg.Message)),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) SendPendingMessageFromAgent(args CommandArgs) {
	proc, err := h.throwToAgent(args, RegisteredCommands().SendPendingMessage.Command)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to process command: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	if proc {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Processing your request to send message..."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	var pending_msg AgentOnHoldMessage
	filter := h.pendingLookupFilter(args, "send_message")
	err = databases.MongoManager.FindOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		filter,
		&pending_msg,
	)

	if err != nil {
		if err == databases.ErrDocumentNotFound {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("No pending messages found."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Error retrieving pending message: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	new_jid, err := h.waclient.ParseJID(pending_msg.PendingNumber)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Invalid pending number format: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	err = h.waclient.SendText(context.Background(), new_jid.String(), &waE2E.Message{
		Conversation: proto.String(pending_msg.Message),
	})
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to send pending message: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	// Clear the pending message after sending
	delete_filter := h.pendingLookupFilter(args, "send_message")
	if pending_msg.User != "" {
		delete_filter = bson.M{"user": pending_msg.User, "parameter": "send_message"}
	}
	results, err := databases.MongoManager.DeleteOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		delete_filter,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to clear pending message: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if results.DeletedCount == 0 {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Pending message sent but failed to clear from database."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	name := pending_msg.PendingNumber

	contact_info, err := h.waclient.GetContact(context.Background(), pending_msg.PendingNumber)
	if err != nil {
		log.Printf("error getting contact info for pending number %s: %v", pending_msg.PendingNumber, err)
	}

	name = contact_info.PushName
	if contact_info.FullName != "" {
		name = contact_info.FullName
	}

	err = h.manager.StoreInboxMessage(ports.InboxMessage{
		JID:        new_jid,
		MsgID:      pkg.GenerateUID(),
		FullName:   contact_info.FullName,
		PushName:   contact_info.PushName,
		Number:     pending_msg.PendingNumber,
		Message:    pending_msg.Message,
		FromMe:     true,
		ReceivedAt: time.Now().Unix(),
		Read:       false,
	})
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(err.Error()),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
	}

	senderHistoryMessage := fmt.Sprintf(
		"SYSTEM EVENT: The pending WhatsApp message to %s (%s) has been confirmed with /send and sent successfully.\nSent message:\n%s",
		name,
		pending_msg.PendingNumber,
		pending_msg.Message,
	)

	resolvedSender := h.resolveSender(args.Evt)
	// Keep peer-to-peer link between authorized requester and receiver so replies
	// are proactively routed back even when auto-reply-config is OFF.
	h.registerPeerRelayOutbound(
		h.requesterThreadChatJID(args, resolvedSender),
		resolvedSender.ToNonAD().String(),
		args.Evt.Info.PushName,
		new_jid.ToNonAD().String(),
		name,
		pending_msg.Message,
		"",
	)
	// Inject the actual natural outbound message (not a robotic SYSTEM EVENT wrapper)
	// so when the recipient replies, Reply Agent continues the conversation seamlessly.
	recipientHistoryMessage := strings.TrimSpace(pending_msg.Message)
	if recipientHistoryMessage == "" {
		recipientHistoryMessage = fmt.Sprintf("[Sent message to %s]", pending_msg.PendingNumber)
	}

	senderReplyStatus, err := h.recordAgentHistory(
		context.Background(),
		resolvedSender,
		h.isFromGroup(args.Evt),
		senderHistoryMessage,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Message was sent, but failed to notify sender agent history: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	recipientReplyStatus, err := h.recordAgentHistory(
		context.Background(),
		new_jid,
		recipientThreadGroupID(new_jid),
		recipientHistoryMessage,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Message was sent, but failed to notify recipient agent history: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if senderReplyStatus == ai_providers_api.SUCCESS && recipientReplyStatus == ai_providers_api.SUCCESS {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("⚙️ Message has been sent by the agent"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	} else {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Message was sent, but failed to update all agent histories."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	}

}

func (h *Agents) UnsendPendingMessageFromAgent(args CommandArgs) {
	var pending_msg AgentOnHoldMessage
	filter := h.pendingLookupFilter(args, "send_message")
	err := databases.MongoManager.FindOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		filter,
		&pending_msg,
	)

	if err != nil {
		if err == databases.ErrDocumentNotFound {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("No pending messages found."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Error retrieving pending message: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	deleteFilter := h.pendingLookupFilter(args, "send_message")
	if pending_msg.User != "" {
		deleteFilter = bson.M{"user": pending_msg.User, "parameter": "send_message"}
	}
	results, err := databases.MongoManager.DeleteOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		deleteFilter,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to cancel pending message: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if results.DeletedCount == 0 {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("No pending messages found."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	name := pending_msg.PendingNumber
	contact_info, err := h.waclient.GetContact(context.Background(), pending_msg.PendingNumber)
	if err != nil {
		log.Printf("error getting contact info for pending number %s: %v", pending_msg.PendingNumber, err)
	}

	name = contact_info.PushName
	if contact_info.FullName != "" {
		name = contact_info.FullName
	}

	resolvedSender := h.resolveSender(args.Evt)
	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				Role:    h.isFromGroup(args.Evt),
				Content: fmt.Sprintf("Send message to %s has been canceled.", name),
			},
		},
		true,
		ports.HISTORY,
		resolvedSender,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to send cancellation confirmation: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if replyStatus == ai_providers_api.SUCCESS {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("⚙️ Tell Agent to Unsend Pending Message"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	}
}

func (h *Agents) GetPendingFile(args CommandArgs) {
	var pending_file AgentOnHoldFile
	filter := h.pendingLookupFilter(args, "send_file")
	err := databases.MongoManager.FindOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		filter,
		&pending_file,
	)
	if err != nil {
		if err == databases.ErrDocumentNotFound {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("No pending files found."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Error retrieving pending file: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(fmt.Sprintf("Pending file to send to %s:\n\nFile: %s\nCaption: %s", pending_file.PendingNumber, pending_file.PendingFile, pending_file.PendingCaption)),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) SendPendingFileFromAgent(args CommandArgs) {

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("⚙️ Processing your request to send file..."),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
		return
	}

	go func() {
		proc, err := h.throwToAgent(args, RegisteredCommands().SendPendingFile.Command)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to process command: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if proc {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Processing your request to send file..."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		var pending_file AgentOnHoldFile
		filter := h.pendingLookupFilter(args, "send_file")
		err = databases.MongoManager.FindOne(
			h.config.Databases.MongoDB.DBAlias,
			h.config.Databases.MongoDB.DBName,
			h.pendingCollectionName(),
			filter,
			&pending_file,
		)

		if err != nil {
			if err == databases.ErrDocumentNotFound {
				if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
					Conversation: proto.String("No pending files found."),
				}); err != nil {
					log.Printf("failed to send reply message: %v", err)
				}
				return
			}
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Error retrieving pending file: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		new_jid, err := h.waclient.ParseJID(pending_file.PendingNumber)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Invalid pending number format: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		caption := pending_file.PendingCaption
		if caption == "" {
			caption = "File attached"
		}

		err = h.waclient.SendFile(context.Background(), new_jid.String(), pending_file.PendingFile, caption)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to send pending file: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		if err := os.Remove(pending_file.PendingFile); err != nil {
			log.Printf("failed to delete file: %v", err)
		}

		// Clear the pending file after sending
		delete_filter := h.pendingLookupFilter(args, "send_file")
		if pending_file.User != "" {
			delete_filter = bson.M{"user": pending_file.User, "parameter": "send_file"}
		}
		results, err := databases.MongoManager.DeleteOne(
			h.config.Databases.MongoDB.DBAlias,
			h.config.Databases.MongoDB.DBName,
			h.pendingCollectionName(),
			delete_filter,
		)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to clear pending file: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		if results.DeletedCount == 0 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Pending file sent but failed to clear from database."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		name := pending_file.PendingNumber

		contact_info, err := h.waclient.GetContact(context.Background(), pending_file.PendingNumber)
		if err != nil {
			log.Printf("error getting contact info for pending number %s: %v", pending_file.PendingNumber, err)
		}

		name = contact_info.PushName
		if contact_info.FullName != "" {
			name = contact_info.FullName
		}

		err = h.manager.StoreInboxMessage(ports.InboxMessage{
			JID:        new_jid,
			MsgID:      pkg.GenerateUID(),
			FullName:   contact_info.FullName,
			PushName:   contact_info.PushName,
			Number:     pending_file.PendingNumber,
			Message:    fmt.Sprintf("[File Attached] %s", pending_file.PendingCaption),
			FromMe:     true,
			ReceivedAt: time.Now().Unix(),
			Read:       false,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(err.Error()),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
		}

		senderHistoryMessage := fmt.Sprintf(
			"SYSTEM EVENT: The pending WhatsApp file to %s (%s) has been confirmed with /file-send and sent successfully.\nFile: %s\nCaption: %s",
			name,
			pending_file.PendingNumber,
			pending_file.PendingFile,
			pending_file.PendingCaption,
		)

		resolvedSender := h.resolveSender(args.Evt)
		fileSummary := strings.TrimSpace(pending_file.PendingCaption)
		if fileSummary == "" {
			fileSummary = fmt.Sprintf("[File sent: %s]", pending_file.PendingFile)
		}
		h.registerPeerRelayOutbound(
			h.requesterThreadChatJID(args, resolvedSender),
			resolvedSender.ToNonAD().String(),
			args.Evt.Info.PushName,
			new_jid.ToNonAD().String(),
			name,
			fileSummary,
			"",
		)
		recipientHistoryMessage := fmt.Sprintf(
			"SYSTEM EVENT: The AI agent sent a WhatsApp file to this thread on behalf of %s.\nFile: %s\nCaption: %s",
			resolvedSender.String(),
			pending_file.PendingFile,
			pending_file.PendingCaption,
		)

		senderReplyStatus, err := h.recordAgentHistory(
			context.Background(),
			resolvedSender,
			h.isFromGroup(args.Evt),
			senderHistoryMessage,
		)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("File was sent, but failed to notify sender agent history: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
				return
			}
			return
		}

		recipientReplyStatus, err := h.recordAgentHistory(
			context.Background(),
			new_jid,
			recipientThreadGroupID(new_jid),
			recipientHistoryMessage,
		)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("File was sent, but failed to notify recipient agent history: %v", err)),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
				return
			}
			return
		}

		if senderReplyStatus == ai_providers_api.SUCCESS && recipientReplyStatus == ai_providers_api.SUCCESS {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("⚙️ File has been sent by the agent"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
				return
			}
		} else {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("File was sent, but failed to update all agent histories."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
				return
			}
		}
	}()
}

func (h *Agents) UnsendPendingFileFromAgent(args CommandArgs) {
	var pending_file AgentOnHoldFile
	filter := h.pendingLookupFilter(args, "send_file")
	err := databases.MongoManager.FindOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		filter,
		&pending_file,
	)

	if err != nil {
		if err == databases.ErrDocumentNotFound {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("No pending files found."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Error retrieving pending file: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := os.Remove(pending_file.PendingFile); err != nil {
		log.Printf("failed to delete file: %v", err)
	}

	deleteFilter := h.pendingLookupFilter(args, "send_file")
	if pending_file.User != "" {
		deleteFilter = bson.M{"user": pending_file.User, "parameter": "send_file"}
	}
	results, err := databases.MongoManager.DeleteOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		deleteFilter,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to cancel pending file: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if results.DeletedCount == 0 {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("No pending files found."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	name := pending_file.PendingNumber
	contact_info, err := h.waclient.GetContact(context.Background(), pending_file.PendingNumber)
	if err != nil {
		log.Printf("error getting contact info for pending number %s: %v", pending_file.PendingNumber, err)
	}

	name = contact_info.PushName
	if contact_info.FullName != "" {
		name = contact_info.FullName
	}

	resolvedSender := h.resolveSender(args.Evt)
	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				Role:    h.isFromGroup(args.Evt),
				Content: fmt.Sprintf("Send file to %s has been canceled.", name),
			},
		},
		true,
		ports.HISTORY,
		resolvedSender,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to send cancellation confirmation: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if replyStatus == ai_providers_api.SUCCESS {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("⚙️ Tell Agent to Unsend Pending File"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	}
}

func (h *Agents) SelectAIProvider(args CommandArgs) {
	cmd := RegisteredCommands().SelectProvider
	selected := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))
	list_providers, err := h.chatCompleter.GetAIDataStatus(context.Background())
	if err != nil {
		list_providers = &ports.AIDataStatus{
			ListAIProviders: []string{"ollama", "openrouter", "nvidia", "anthropic", "google"},
		}
		log.Printf("failed to get AI providers: %v", err)
	}

	provider_selected, err := h.manager.GetSelectedAIProvider()
	if err != nil {
		provider_selected = "not set"
	}

	if selected == "" {
		var builder strings.Builder
		if provider_selected != "not set" {
			fmt.Fprintf(&builder, "Current selected AI provider: '%s'.\nSelect a new provider from the list below:\n", provider_selected)
		} else {
			builder.WriteString("Please select an AI provider from the following list:\n")
		}
		for _, provider := range list_providers.ListAIProviders {
			builder.WriteString("- " + provider + "\n")
		}
		builder.WriteString("\nUsage: " + cmd.Command + " [provider_name]")
		builder.WriteString("\nExample: " + cmd.Command + " " + list_providers.ListAIProviders[0])
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(builder.String()),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if !slices.Contains(list_providers.ListAIProviders, selected) {
		var builder strings.Builder
		builder.WriteString(fmt.Sprintf("Invalid provider '%s'. Please select from the following list:\n", selected))
		for _, provider := range list_providers.ListAIProviders {
			builder.WriteString("- " + provider + "\n")
		}
		builder.WriteString("\nUsage: " + cmd.Command + " [provider_name]")
		builder.WriteString("\nExample: " + cmd.Command + " " + list_providers.ListAIProviders[0])
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(builder.String()),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	err = h.manager.SetSelectedAIProvider(selected)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to set selected AI provider: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Selected AI provider has been set to '%s'.", selected))),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
		return
	}
}

type contextBudgetRefresher interface {
	RefreshContextBudget(ctx context.Context) (*ai_providers_api.ContextBudgetRefreshResponse, error)
}

func (h *Agents) appendAutoAdjustedContextSummary(baseMsg string, slots ...string) string {
	refresher, ok := h.chatCompleter.(contextBudgetRefresher)
	if !ok || refresher == nil {
		return baseMsg
	}
	resp, err := refresher.RefreshContextBudget(context.Background())
	if err != nil || resp == nil || len(resp.Budgets) == 0 {
		if err != nil {
			log.Printf("auto context-window refresh skipped after model switch: %v", err)
		}
		return baseMsg
	}

	slotOrder := slots
	if len(slotOrder) == 0 {
		slotOrder = []string{"agent_model", "reply_model", "research_model", "agent_code_model"}
	}
	slotLabels := map[string]string{
		"agent_model":      "main",
		"reply_model":      "reply",
		"research_model":   "research",
		"agent_code_model": "code",
	}

	var b strings.Builder
	b.WriteString(baseMsg)
	b.WriteString("\n\n*Auto Context Window Adjusted:*")
	written := 0
	for _, slot := range slotOrder {
		entry, exists := resp.Budgets[slot]
		if !exists {
			continue
		}
		label := slotLabels[slot]
		if label == "" {
			label = slot
		}
		reservePct := int(entry.ReserveRatio*100 + 0.5)
		fmt.Fprintf(
			&b,
			"\n- %s (%s/%s): %d tok | compact @ %d tok (reserve %d%%) [%s]",
			label,
			entry.Provider,
			entry.Model,
			entry.ContextWindow,
			entry.CompactTriggerTokens,
			reservePct,
			entry.Source,
		)
		written++
	}
	if written == 0 {
		return baseMsg
	}
	return b.String()
}

func (h *Agents) GetContactInfo(args CommandArgs) {
	cmd := RegisteredCommands().GetContactInfo
	number := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))
	if number == "" {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Please provide a phone number to look up. Usage: " + cmd.Command + " [phone_number]"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}
	contact_info, err := h.waclient.GetContact(context.Background(), number)
	if err != nil {
		log.Printf("error getting contact info: %v", err)
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Error retrieving contact info: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	infoText := fmt.Sprintf("Contact Info:\nName: %s\nPush Name: %s",
		contact_info.FullName, contact_info.PushName)

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(infoText),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) ReplyAgent(args CommandArgs) {
	cmd := RegisteredCommands().AgentReply
	prompt := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if prompt == "" {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Please provide a prompt to reply to the agent. Usage: " + cmd.Command + " [prompt]"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	resolvedSender := h.resolveSender(args.Evt)
	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				Role:    h.isFromGroup(args.Evt),
				Content: prompt,
			},
		},
		false,
		ports.HISTORY,
		resolvedSender,
		REPLY_AGENT_ROUTE,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to send reply to agent: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if replyStatus == ai_providers_api.SUCCESS {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("📨 Your message has been sent to the agent."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	} else {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Failed to notify agent about your reply."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	}
}

func (h *Agents) ResearchAgent(args CommandArgs) {
	cmd := RegisteredCommands().AgentResearch
	prompt := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if prompt == "" {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Please provide a prompt to perform research. Usage: " + cmd.Command + " [prompt]"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	resolvedSender := h.resolveSender(args.Evt)
	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				Role:    h.isFromGroup(args.Evt),
				Content: prompt,
			},
		},
		true,
		ports.HISTORY,
		resolvedSender,
		RESEARCH_AGENT_ROUTE,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to perform research: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if replyStatus == ai_providers_api.SUCCESS {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("🔎 Research Agent is processing your request... Please wait."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	}

}

func (h *Agents) AgentCode(args CommandArgs) {
	cmd := RegisteredCommands().AgentCode
	prompt := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if prompt == "" {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Please provide a prompt to generate code. Usage: " + cmd.Command + " [prompt]"),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	resolvedSender := h.resolveSender(args.Evt)
	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				Role:    h.isFromGroup(args.Evt),
				Content: prompt,
			},
		},
		true,
		ports.HISTORY,
		resolvedSender,
		CHAT_AGENT_ROUTE,
	)
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to generate code: %v", err)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if replyStatus == ai_providers_api.SUCCESS {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("⚙️ Agent Process... Please wait while the agent processes your request."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	} else {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Failed to notify agent about code generation."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
	}

}

func (h *Agents) OllamaConfig(args CommandArgs) {
	cmd := RegisteredCommands().OllamaConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		ollama_config_info := cfg_struct.GetOllamaConfig()
		config_help := "Ollama Config Command Usage:\n" +
			"To set host: `/ollama-config host [hostname]`\n" +
			"To set model: `/ollama-config model [model_name]`\n" +
			"To set embed model: `/ollama-config embed-model [embed_model_name]`\n" +
			"Example: `/ollama-config host http://localhost:11434`\n" +
			"Example embed: `/ollama-config embed-model embeddinggemma-2:latest`\n" +
			"\n*See Ollama models on*\n https://ollama.com/search" +
			"\n\n*Current Ollama Config:*\n" +
			fmt.Sprintf("- Host: %s\n", ollama_config_info.BaseURL) +
			fmt.Sprintf("- Model: %s\n", ollama_config_info.Model) +
			fmt.Sprintf("- Embed Model: %s\n", ollama_config_info.EmbedModel)

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "host "); ok {
		host := strings.TrimSpace(after)
		err := cfg_struct.UpdateOllamaConfig(cfg_struct.OllamaConfig{BaseURL: host})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Ollama host. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Ollama host set to '%s'.", host)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		model := strings.TrimSpace(after)
		err := cfg_struct.UpdateOllamaConfig(cfg_struct.OllamaConfig{Model: model})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Ollama model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Ollama model set to '%s'.", model))),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "embed-model "); ok {
		embedModel := strings.TrimSpace(after)
		if embedModel == "" {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/ollama-config embed-model [embed_model_name]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateOllamaConfig(cfg_struct.OllamaConfig{EmbedModel: embedModel})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Ollama embed model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Ollama embed model set to '%s'.", embedModel)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid config command. Usage:\n" +
			"To set host: `/ollama-config host [hostname]`\n" +
			"To set model: `/ollama-config model [model_name]`\n" +
			"To set embed model: `/ollama-config embed-model [embed_model_name]`\n" +
			"Example: `/ollama-config host http://localhost:11434`\n" +
			"\n*See Ollama models on*\n https://ollama.com/search"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) OpenRouterConfig(args CommandArgs) {
	cmd := RegisteredCommands().OpenRouterConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		openrouter_config_info := cfg_struct.GetOpenRouterConfig()
		config_help := "OpenRouter Config Command Usage:\n" +
			"To set API key: `/openrouter-config api-key [your_api_key]`\n" +
			"To delete API key: `/openrouter-config api-key delete`\n" +
			"To set model: `/openrouter-config model [model_name]`\n" +
			"Example: `/openrouter-config api-key sk-xxxxxx`\n" +
			"\n*See OpenRouter API documentation on*\n https://openrouter.ai/models" +
			"\n*Current OpenRouter Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(openrouter_config_info.APIKey, 4, 4)) +
			fmt.Sprintf("- Model: %s\n", openrouter_config_info.Model)

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		apiKey := strings.TrimSpace(after)
		if strings.ToLower(apiKey) == "delete" {
			apiKey = "-DELETE-"
		}
		err := cfg_struct.UpdateOpenRouterConfig(cfg_struct.OpenRouterConfig{APIKey: apiKey})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set OpenRouter API key. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "OpenRouter API key has been updated."
		if apiKey == "-DELETE-" {
			successMsg = "OpenRouter API key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		model := strings.TrimSpace(after)
		err := cfg_struct.UpdateOpenRouterConfig(cfg_struct.OpenRouterConfig{Model: model})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set OpenRouter model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary("OpenRouter model has been updated.")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid config command. Usage:\n" +
			"To set OpenRouter API key: `/openrouter-config api-key [your_api_key]`\n" +
			"To delete API key: `/openrouter-config api-key delete`\n" +
			"Example: `/openrouter-config api-key sk-xxxxxx`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) NvidiaConfig(args CommandArgs) {
	cmd := RegisteredCommands().NvidiaConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		nvidia_config_info := cfg_struct.GetNvidiaConfig()
		config_help := "NVIDIA Config Command Usage:\n" +
			"To set API key: `/nvidia-config api-key [your_api_key]`\n" +
			"To delete API key: `/nvidia-config api-key delete`\n" +
			"To set model: `/nvidia-config model [model_name]`\n" +
			"To set embed model: `/nvidia-config embed-model [embed_model_name]`\n" +
			"Example: `/nvidia-config api-key sk-xxxxxx`\n" +
			"Example embed: `/nvidia-config embed-model nvidia/nemotron-3.5-embed-1b`\n" +
			"\n*See NVIDIA API models on*\n https://build.nvidia.com/models" +
			"\n*Current NVIDIA Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(nvidia_config_info.APIKey, 4, 4)) +
			fmt.Sprintf("- Model: %s\n", nvidia_config_info.Model) +
			fmt.Sprintf("- Embed Model: %s\n", nvidia_config_info.EmbedModel)

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		apiKey := strings.TrimSpace(after)
		if strings.ToLower(apiKey) == "delete" {
			apiKey = "-DELETE-"
		}
		err := cfg_struct.UpdateNvidiaConfig(cfg_struct.NvidiaConfig{APIKey: apiKey})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set NVIDIA API key. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "NVIDIA API key has been updated."
		if apiKey == "-DELETE-" {
			successMsg = "NVIDIA API key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		model := strings.TrimSpace(after)
		err := cfg_struct.UpdateNvidiaConfig(cfg_struct.NvidiaConfig{Model: model})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set NVIDIA model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary("NVIDIA model has been updated.")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "embed-model "); ok {
		embedModel := strings.TrimSpace(after)
		if embedModel == "" {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/nvidia-config embed-model [embed_model_name]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateNvidiaConfig(cfg_struct.NvidiaConfig{EmbedModel: embedModel})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set NVIDIA embed model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("NVIDIA embed model set to '%s'.", embedModel)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid config command. Usage:\n" +
			"To set NVIDIA API key: `/nvidia-config api-key [your_api_key]`\n" +
			"To delete API key: `/nvidia-config api-key delete`\n" +
			"To set model: `/nvidia-config model [model_name]`\n" +
			"To set embed model: `/nvidia-config embed-model [embed_model_name]`\n" +
			"Example: `/nvidia-config api-key sk-xxxxxx`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) AnthropicConfig(args CommandArgs) {
	cmd := RegisteredCommands().AnthropicConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		anthropic_config_info := cfg_struct.GetAnthropicConfig()
		config_help := "Anthropic Config Command Usage:\n" +
			"To set API key: `/anthropic-config api-key [your_api_key]`\n" +
			"To delete API key: `/anthropic-config api-key delete`\n" +
			"To set model: `/anthropic-config model [model_name]`\n" +
			"To set Base URL: `/anthropic-config base-url [url]`\n" +
			"To set AuthToken: `/anthropic-config auth-token [token]`\n" +
			"To delete AuthToken: `/anthropic-config auth-token delete`\n" +
			"Example: `/anthropic-config api-key sk-xxxxxx`\n" +
			"\n*See Anthropic API documentation on*\n https://platform.claude.com/docs/en/about-claude/models/overview" +
			"\n*Current Anthropic Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(anthropic_config_info.APIKey, 4, 4)) +
			fmt.Sprintf("- Model: %s\n", anthropic_config_info.Model) +
			fmt.Sprintf("- Base URL: %s\n", anthropic_config_info.BaseURL) +
			fmt.Sprintf("- Auth Token: %s\n", pkg.MaskString(anthropic_config_info.AuthToken, 4, 4))

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		apiKey := strings.TrimSpace(after)
		if strings.ToLower(apiKey) == "delete" {
			apiKey = "-DELETE-"
		}
		err := cfg_struct.UpdateAnthropicConfig(cfg_struct.AnthropicConfig{APIKey: apiKey})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Anthropic API key. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "Anthropic API key has been updated."
		if apiKey == "-DELETE-" {
			successMsg = "Anthropic API key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		model := strings.TrimSpace(after)
		err := cfg_struct.UpdateAnthropicConfig(cfg_struct.AnthropicConfig{Model: model})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Anthropic model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary("Anthropic model has been updated.")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "base-url "); ok {
		baseURL := strings.TrimSpace(after)
		err := cfg_struct.UpdateAnthropicConfig(cfg_struct.AnthropicConfig{BaseURL: baseURL})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Anthropic Base URL. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Anthropic Base URL has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "auth-token "); ok {
		authToken := strings.TrimSpace(after)
		if strings.ToLower(authToken) == "delete" {
			authToken = "-DELETE-"
		}
		err := cfg_struct.UpdateAnthropicConfig(cfg_struct.AnthropicConfig{AuthToken: authToken})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to set Anthropic Auth Token. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "Anthropic Auth Token has been updated."
		if authToken == "-DELETE-" {
			successMsg = "Anthropic Auth Token has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid config command. Usage:\n" +
			"To set Anthropic API key: `/anthropic-config api-key [your_api_key]`\n" +
			"To delete API key: `/anthropic-config api-key delete`\n" +
			"To delete AuthToken: `/anthropic-config auth-token delete`\n" +
			"Example: `/anthropic-config api-key sk-xxxxxx`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) GoogleConfig(args CommandArgs) {
	cmd := RegisteredCommands().GoogleConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		google_config_info := cfg_struct.GetGoogleConfig()
		config_help := "Google Config Command Usage:\n" +
			"To set API Key: `/google-config api-key [api_key]`\n" +
			"To delete API Key: `/google-config api-key delete`\n" +
			"To set Model: `/google-config model [model]`\n" +
			"To set Image Model: `/google-config img-model [img_model]`\n" +
			"Example: `/google-config model gemini-2.5-flash`\n\n" +
			"*Current Google Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(google_config_info.APIKey, 4, 4)) +
			fmt.Sprintf("- Model: %s\n", google_config_info.Model) +
			fmt.Sprintf("- Image Model: %s\n", google_config_info.ImgModel)
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/google-config api-key [api_key]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		api_key := configArgs[0]
		if strings.ToLower(api_key) == "delete" {
			api_key = "-DELETE-"
		}
		err := cfg_struct.UpdateGoogleConfig(cfg_struct.GoogleConfig{
			APIKey: api_key,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update google config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "Google config has been updated."
		if api_key == "-DELETE-" {
			successMsg = "Google API Key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/google-config model [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		model := configArgs[0]
		err := cfg_struct.UpdateGoogleConfig(cfg_struct.GoogleConfig{
			Model: model,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update google config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Google model has been updated to '%s'.", model))),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "img-model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/google-config img-model [img_model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		img_model := configArgs[0]
		err := cfg_struct.UpdateGoogleConfig(cfg_struct.GoogleConfig{
			ImgModel: img_model,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update google config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Google config has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid google config command. Usage:\n" +
			"To set API Key: `/google-config api-key [api_key]`\n" +
			"To delete API Key: `/google-config api-key delete`\n" +
			"To set Model: `/google-config model [model]`\n" +
			"To set Image Model: `/google-config img-model [img_model]`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) MinimaxConfig(args CommandArgs) {
	cmd := RegisteredCommands().MinimaxConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		minimax_config_info := cfg_struct.GetMinimaxConfig()
		config_help := "Minimax Config Command Usage:\n" +
			"To set API Key: `/minimax-config api-key [api_key]`\n" +
			"To delete API Key: `/minimax-config api-key delete`\n" +
			"To set Group ID: `/minimax-config group-id [group_id]`\n" +
			"To delete Group ID: `/minimax-config group-id delete`\n" +
			"To set Model: `/minimax-config model [model]`\n" +
			"To set Image Model: `/minimax-config img-model [img_model]`\n" +
			"Example: `/minimax-config model image-01`\n\n" +
			"*Current Minimax Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(minimax_config_info.APIKey, 4, 4)) +
			fmt.Sprintf("- Group ID: %s\n", minimax_config_info.GroupID) +
			fmt.Sprintf("- Model: %s\n", minimax_config_info.Model) +
			fmt.Sprintf("- Image Model: %s\n", minimax_config_info.ImgModel)
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/minimax-config api-key [api_key]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		api_key := configArgs[0]
		if strings.ToLower(api_key) == "delete" {
			api_key = "-DELETE-"
		}
		err := cfg_struct.UpdateMinimaxConfig(cfg_struct.MinimaxConfig{
			APIKey: api_key,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update minimax config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "Minimax config has been updated."
		if api_key == "-DELETE-" {
			successMsg = "Minimax API Key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "group-id "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/minimax-config group-id [group_id]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		group_id := configArgs[0]
		if strings.ToLower(group_id) == "delete" {
			group_id = "-DELETE-"
		}
		err := cfg_struct.UpdateMinimaxConfig(cfg_struct.MinimaxConfig{
			GroupID: group_id,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update minimax config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "Minimax Group ID has been updated."
		if group_id == "-DELETE-" {
			successMsg = "Minimax Group ID has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/minimax-config model [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		model := configArgs[0]
		err := cfg_struct.UpdateMinimaxConfig(cfg_struct.MinimaxConfig{
			Model: model,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update minimax config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Minimax model has been updated to '%s'.", model))),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "img-model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/minimax-config img-model [img_model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		img_model := configArgs[0]
		err := cfg_struct.UpdateMinimaxConfig(cfg_struct.MinimaxConfig{
			ImgModel: img_model,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update minimax config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Minimax config has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid minimax config command. Usage:\n" +
			"To set API Key: `/minimax-config api-key [api_key]`\n" +
			"To delete API Key: `/minimax-config api-key delete`\n" +
			"To set Model: `/minimax-config model [model]`\n" +
			"To set Image Model: `/minimax-config img-model [img_model]`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) OpenAIConfig(args CommandArgs) {
	cmd := RegisteredCommands().OpenAIConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		openai_config_info := cfg_struct.GetOpenAIConfig()
		config_help := "OpenAI Config Command Usage:\n" +
			"To set API Key: `/openai-config api-key [api_key]`\n" +
			"To delete API Key: `/openai-config api-key delete`\n" +
			"To set Model: `/openai-config model [model]`\n" +
			"To set Image Model: `/openai-config img-model [img_model]`\n" +
			"To set Image Quality: `/openai-config img-quality [low|medium|high|auto]`\n" +
			"To set Embed Model: `/openai-config embed-model [embed_model]`\n" +
			"Example: `/openai-config model gpt-5`\n" +
			"Example embed: `/openai-config embed-model text-embedding-3-small`\n\n" +
			"*Current OpenAI Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(openai_config_info.APIKey, 4, 4)) +
			fmt.Sprintf("- Model: %s\n", openai_config_info.Model) +
			fmt.Sprintf("- Image Model: %s\n", openai_config_info.ImgModel) +
			fmt.Sprintf("- Image Quality: %s\n", openai_config_info.ImgQuality) +
			fmt.Sprintf("- Embed Model: %s\n", openai_config_info.EmbedModel)
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/openai-config api-key [api_key]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		api_key := configArgs[0]
		if strings.ToLower(api_key) == "delete" {
			api_key = "-DELETE-"
		}
		err := cfg_struct.UpdateOpenAIConfig(cfg_struct.OpenAIConfig{
			APIKey: api_key,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update OpenAI config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "OpenAI config has been updated."
		if api_key == "-DELETE-" {
			successMsg = "OpenAI API Key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/openai-config model [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		model := configArgs[0]
		err := cfg_struct.UpdateOpenAIConfig(cfg_struct.OpenAIConfig{
			Model: model,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update OpenAI config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("OpenAI model has been updated to '%s'.", model))),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "img-model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/openai-config img-model [img_model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		img_model := configArgs[0]
		err := cfg_struct.UpdateOpenAIConfig(cfg_struct.OpenAIConfig{
			ImgModel: img_model,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update OpenAI config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("OpenAI config has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "img-quality "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/openai-config img-quality [low|medium|high|auto]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		img_quality := strings.ToLower(configArgs[0])
		switch img_quality {
		case "low", "medium", "high", "auto":
		default:
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid image quality. Use one of: low, medium, high, auto."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		err := cfg_struct.UpdateOpenAIConfig(cfg_struct.OpenAIConfig{
			ImgQuality: img_quality,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update OpenAI config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("OpenAI config has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "embed-model "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/openai-config embed-model [embed_model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		embedModel := configArgs[0]
		err := cfg_struct.UpdateOpenAIConfig(cfg_struct.OpenAIConfig{
			EmbedModel: embedModel,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update OpenAI embed model. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("OpenAI embed model set to '%s'.", embedModel)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid OpenAI config command. Usage:\n" +
			"To set API Key: `/openai-config api-key [api_key]`\n" +
			"To delete API Key: `/openai-config api-key delete`\n" +
			"To set Model: `/openai-config model [model]`\n" +
			"To set Image Model: `/openai-config img-model [img_model]`\n" +
			"To set Image Quality: `/openai-config img-quality [low|medium|high|auto]`\n" +
			"To set Embed Model: `/openai-config embed-model [embed_model]`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) TavilyConfig(args CommandArgs) {
	cmd := RegisteredCommands().TavilyConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		tavilyConfigInfo := cfg_struct.GetTavilyConfig()
		configHelp := "Tavily Config Command Usage:\n" +
			"To set API Key: `/tavily-config api-key [api_key]`\n" +
			"To delete API Key: `/tavily-config api-key delete`\n" +
			"Example: `/tavily-config api-key tvly-xxxxxx`\n\n" +
			"*Current Tavily Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(tavilyConfigInfo.APIKey, 4, 4))

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(configHelp),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/tavily-config api-key [api_key]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		apiKey := configArgs[0]
		if strings.ToLower(apiKey) == "delete" {
			apiKey = "-DELETE-"
		}

		err := cfg_struct.UpdateTavilyConfig(cfg_struct.TavilyConfigDB{
			APIKey: apiKey,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update Tavily config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "Tavily config has been updated."
		if apiKey == "-DELETE-" {
			successMsg = "Tavily API Key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid Tavily config command. Usage:\n" +
			"To set API Key: `/tavily-config api-key [api_key]`\n" +
			"To delete API Key: `/tavily-config api-key delete`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) LangSmithConfig(args CommandArgs) {
	cmd := RegisteredCommands().LangSmithConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		langSmithConfigInfo := cfg_struct.LangSmithConfig{}.GetLangSmithConfig()
		configHelp := "LangSmith Config Command Usage:\n" +
			"To set API Key: `/langsmith-config api-key [api_key]`\n" +
			"To delete API Key: `/langsmith-config api-key delete`\n" +
			"To set project name: `/langsmith-config project-name [project_name]`\n" +
			"Example: `/langsmith-config project-name wa_bot_ai_trace`\n\n" +
			"*Current LangSmith Config:*\n" +
			fmt.Sprintf("- API Key: %s\n", pkg.MaskString(langSmithConfigInfo.APIKey(), 4, 4)) +
			fmt.Sprintf("- Project Name: %s\n", langSmithConfigInfo.ProjectName())

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(configHelp),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "api-key "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 1 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/langsmith-config api-key [api_key]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		apiKey := configArgs[0]
		if strings.ToLower(apiKey) == "delete" {
			apiKey = "-DELETE-"
		}

		err := cfg_struct.UpdateLangSmithConfig(cfg_struct.LangSmithConfigDB{
			APIKey: apiKey,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update LangSmith config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		successMsg := "LangSmith config has been updated."
		if apiKey == "-DELETE-" {
			successMsg = "LangSmith API Key has been deleted."
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(successMsg),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "project-name "); ok {
		projectName := strings.TrimSpace(after)
		if projectName == "" {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/langsmith-config project-name [project_name]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		err := cfg_struct.UpdateLangSmithConfig(cfg_struct.LangSmithConfigDB{
			ProjectName: projectName,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update LangSmith config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("LangSmith project name has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid LangSmith config command. Usage:\n" +
			"To set API Key: `/langsmith-config api-key [api_key]`\n" +
			"To delete API Key: `/langsmith-config api-key delete`\n" +
			"To set project name: `/langsmith-config project-name [project_name]`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) GinServerConfig(args CommandArgs) {
	cmd := RegisteredCommands().GinServerConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		ginConfigInfo := cfg_struct.GinServerConfig{}.GetGinConfig()
		configHelp := "Gin Server Config Command Usage:\n" +
			"To set host: `/gin-server-config host [host]`\n" +
			"To set port: `/gin-server-config port [port]`\n" +
			"To set app mode: `/gin-server-config app-mode [debug|release|test]`\n" +
			"Example: `/gin-server-config host localhost`\n\n" +
			"*Current Gin Server Config:*\n" +
			fmt.Sprintf("- Host: %s\n", ginConfigInfo.Host) +
			fmt.Sprintf("- Port: %s\n", ginConfigInfo.Port) +
			fmt.Sprintf("- App Mode: %s\n", ginConfigInfo.AppMod)

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(configHelp),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "host "); ok {
		host := strings.TrimSpace(after)
		if host == "" {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/gin-server-config host [host]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		err := cfg_struct.UpdateGinServerConfig(cfg_struct.GinServerConfig{
			Host: host,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update Gin server config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Gin server host has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "port "); ok {
		port := strings.TrimSpace(after)
		portNumber, err := strconv.Atoi(port)
		if err != nil || portNumber <= 0 || portNumber > 65535 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid port. Use a number between 1 and 65535."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		err = cfg_struct.UpdateGinServerConfig(cfg_struct.GinServerConfig{
			Port: port,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update Gin server config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Gin server port has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "app-mode "); ok {
		appMode := cfg_struct.GinMod(strings.ToLower(strings.TrimSpace(after)))
		switch appMode {
		case cfg_struct.DebugMode, cfg_struct.ReleaseMode, cfg_struct.TestMode:
		default:
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid app mode. Use one of: debug, release, test."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		err := cfg_struct.UpdateGinServerConfig(cfg_struct.GinServerConfig{
			AppMod: appMode,
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update Gin server config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Gin server app mode has been updated."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid Gin server config command. Usage:\n" +
			"To set host: `/gin-server-config host [host]`\n" +
			"To set port: `/gin-server-config port [port]`\n" +
			"To set app mode: `/gin-server-config app-mode [debug|release|test]`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) AutoReplyAIUpdateConfig(args CommandArgs) {
	cmd := RegisteredCommands().AutoReplyAIConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		auto_reply_stat := h.config.App.AIReply.Enable()
		config_help := "Auto-Reply AI Config Command Usage:\n" +
			fmt.Sprintf("To enable auto-reply AI: `%s enable`\n", cmd.Command) +
			fmt.Sprintf("To disable auto-reply AI: `%s disable`\n", cmd.Command) +
			fmt.Sprintf("Example: `%s enable`\n", cmd.Command) +
			"\n*Current Auto-Reply AI Config:*\n" +
			fmt.Sprintf("- Enabled: %t\n", auto_reply_stat)

		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}

		return
	}

	if configText == "enable" {
		enable := h.config.App.AIReply.Enable()
		if enable {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Auto-Reply AI is already enabled."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateAIReplyConfig(true)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to enable Auto-Reply AI. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Auto-Reply AI has been enabled."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if configText == "disable" {
		enable := h.config.App.AIReply.Enable()
		if !enable {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Auto-Reply AI is already disabled."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateAIReplyConfig(false)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to disable Auto-Reply AI. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("Auto-Reply AI has been disabled."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid command. Usage:\n" +
			fmt.Sprintf("To enable auto-reply AI: `%s enable`\n", cmd.Command) +
			fmt.Sprintf("To disable auto-reply AI: `%s disable`", cmd.Command)),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) AIGroupInteractionUpdateConfig(args CommandArgs) {
	cmd := RegisteredCommands().AIGroupInteractionConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	if configText == "" {
		group_interaction_stat := h.config.App.AIGroupInterraction.Enable()
		config_help := "AI Group Interaction Config Command Usage:\n" +
			"To enable AI group interaction: `/ai-group-interaction-config enable`\n" +
			"To disable AI group interaction: `/ai-group-interaction-config disable`\n" +
			"Example: `/ai-group-interaction-config enable`\n" +
			"\n*Current AI Group Interaction Config:*\n" +
			fmt.Sprintf("- Enabled: %t\n", group_interaction_stat)
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if configText == "enable" {
		enable := h.config.App.AIGroupInterraction.Enable()
		if enable {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("AI Group Interaction is already enabled."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateAIGroupInteractionConfig(true)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to enable AI Group Interaction. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("AI Group Interaction has been enabled."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if configText == "disable" {
		enable := h.config.App.AIGroupInterraction.Enable()
		if !enable {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("AI Group Interaction is already disabled."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateAIGroupInteractionConfig(false)
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to disable AI Group Interaction. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("AI Group Interaction has been disabled."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid command. Usage:\n" +
			"To enable AI group interaction: `/ai-group-interaction-config enable`\n" +
			"To disable AI group interaction: `/ai-group-interaction-config disable`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}

}

func (h *Agents) AgentModelUpdateConfig(args CommandArgs) {
	cmd := RegisteredCommands().AgentModelConfig
	configText := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))
	list_providers, err := h.chatCompleter.GetAIDataStatus(context.Background())
	if err != nil {
		list_providers = &ports.AIDataStatus{
			ListAIProviders: []string{"ollama", "openrouter", "nvidia", "anthropic", "google"},
		}
		log.Printf("failed to get AI providers: %v", err)
	}

	if configText == "" {
		config_help := "Agent Model Config Command Usage:\n" +
			"To set main agent model: `/agent-model-config main [provider] [model]`\n" +
			"To set code agent model: `/agent-model-config code [provider] [model]`\n" +
			"To set research agent model: `/agent-model-config research [provider] [model]`\n" +
			"To set reply agent model: `/agent-model-config reply [provider] [model]`\n" +
			"To set embed model: `/agent-model-config embed [provider] [model]`\n" +
			"Example: `/agent-model-config main ollama llama3`\n" +
			"Example embed: `/agent-model-config embed ollama embeddinggemma-2:latest`\n" +
			"\n*Current Agent Model Config:*\n" +
			"- *Main Agent:*\n" +
			fmt.Sprintf("  - Provider: %s\n", h.config.App.AgentConfigModels.AgentModel.AgentProvider()) +
			fmt.Sprintf("  - Model: %s\n", h.config.App.AgentConfigModels.AgentModel.AgentModel()) +
			"- *Code Agent Model:*\n" +
			fmt.Sprintf("  - Provider: %s\n", h.config.App.AgentConfigModels.AgentCodeModel.AgentProvider()) +
			fmt.Sprintf("  - Model: %s\n", h.config.App.AgentConfigModels.AgentCodeModel.AgentModel()) +
			"- *Research Agent Model:*\n" +
			fmt.Sprintf("  - Provider: %s\n", h.config.App.AgentConfigModels.ResearchModel.AgentProvider()) +
			fmt.Sprintf("  - Model: %s\n", h.config.App.AgentConfigModels.ResearchModel.AgentModel()) +
			"- *Reply Agent Model:*\n" +
			fmt.Sprintf("  - Provider: %s\n", h.config.App.AgentConfigModels.ReplyModel.AgentProvider()) +
			fmt.Sprintf("  - Model: %s\n", h.config.App.AgentConfigModels.ReplyModel.AgentModel()) +
			"- *Embed Model:*\n" +
			fmt.Sprintf("  - Provider: %s\n", h.config.App.AgentConfigModels.EmbedModel.AgentProvider()) +
			fmt.Sprintf("  - Model: %s\n", h.config.App.AgentConfigModels.EmbedModel.AgentModel()) +
			"\n*Supported Embed Providers:*\n- ollama (default)\n- openai\n- nvidia\n" +
			"\n*Supported Providers:*\n- " +
			strings.Join(list_providers.ListAIProviders, "\n- ")
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(config_help),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "main "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 2 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/agent-model-config main [provider] [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		provider := configArgs[0]
		model := configArgs[1]
		err := cfg_struct.UpdateAgentConfigModels(cfg_struct.AgentConfigModelsDB{
			AgentModel: cfg_struct.AgentProvidersAndModelDB{
				AgentProvider: provider,
				AgentModel:    model,
			},
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update main agent model config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Main agent model has been updated to provider '%s' and model '%s'.", provider, model), "agent_model")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "code "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 2 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/agent-model-config code [provider] [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		provider := configArgs[0]
		model := configArgs[1]
		err := cfg_struct.UpdateAgentConfigModels(cfg_struct.AgentConfigModelsDB{
			AgentCodeModel: cfg_struct.AgentProvidersAndModelDB{
				AgentProvider: provider,
				AgentModel:    model,
			},
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update code agent model config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Code agent model has been updated to provider '%s' and model '%s'.", provider, model), "agent_code_model")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "research "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 2 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/agent-model-config research [provider] [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		provider := configArgs[0]
		model := configArgs[1]
		err := cfg_struct.UpdateAgentConfigModels(cfg_struct.AgentConfigModelsDB{
			ResearchModel: cfg_struct.AgentProvidersAndModelDB{
				AgentProvider: provider,
				AgentModel:    model,
			},
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update research agent model config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Research agent model has been updated to provider '%s' and model '%s'.", provider, model), "research_model")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "reply "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 2 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/agent-model-config reply [provider] [model]`"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		provider := configArgs[0]
		model := configArgs[1]
		err := cfg_struct.UpdateAgentConfigModels(cfg_struct.AgentConfigModelsDB{
			ReplyModel: cfg_struct.AgentProvidersAndModelDB{
				AgentProvider: provider,
				AgentModel:    model,
			},
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update reply agent model config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(h.appendAutoAdjustedContextSummary(fmt.Sprintf("Reply agent model has been updated to provider '%s' and model '%s'.", provider, model), "reply_model")),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if after, ok := strings.CutPrefix(configText, "embed "); ok {
		configArgs := strings.Fields(after)
		if len(configArgs) != 2 {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid command format. Usage: `/agent-model-config embed [provider] [model]` (providers: ollama, openai, nvidia, default)"),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		provider := strings.ToLower(strings.TrimSpace(configArgs[0]))
		model := strings.TrimSpace(configArgs[1])
		switch provider {
		case "ollama", "openai", "nvidia", "default":
		default:
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String("Invalid embed provider. Supported embed providers: ollama, openai, nvidia, default."),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		err := cfg_struct.UpdateAgentConfigModels(cfg_struct.AgentConfigModelsDB{
			EmbedModel: cfg_struct.AgentProvidersAndModelDB{
				AgentProvider: provider,
				AgentModel:    model,
			},
		})
		if err != nil {
			if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("Failed to update embed model config. Error Detail: %s", err.Error())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
			}
			return
		}
		if model != "" && strings.ToLower(model) != "default" {
			switch provider {
			case "ollama":
				_ = cfg_struct.UpdateOllamaConfig(cfg_struct.OllamaConfig{EmbedModel: model})
			case "openai":
				_ = cfg_struct.UpdateOpenAIConfig(cfg_struct.OpenAIConfig{EmbedModel: model})
			case "nvidia":
				_ = cfg_struct.UpdateNvidiaConfig(cfg_struct.NvidiaConfig{EmbedModel: model})
			}
		}
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Embed model has been updated to provider '%s' and model '%s'.", provider, model)),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String("Invalid config command. Usage:\n" +
			"To set main agent model: `/agent-model-config main [provider] [model]`\n" +
			"To set code agent model: `/agent-model-config code [provider] [model]`\n" +
			"To set research agent model: `/agent-model-config research [provider] [model]`\n" +
			"To set reply agent model: `/agent-model-config reply [provider] [model]`\n" +
			"To set embed model: `/agent-model-config embed [provider] [model]`\n" +
			"Example: `/agent-model-config main ollama llama3`"),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) ShowAllContacts(args CommandArgs) {
	cmd := RegisteredCommands().ShowAllContacts
	_ = strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))

	contacts, err := h.waclient.GetAllContacts(context.Background())
	if err != nil {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("Failed to get contacts. Error Detail: %s", err.Error())),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	if len(contacts) == 0 {
		if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
			Conversation: proto.String("No contacts found."),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
		}
		return
	}

	var contactListBuilder strings.Builder
	contactListBuilder.WriteString("Contact List:\n")
	for jid, contact := range contacts {
		if contact.Found {
			fmt.Fprintf(&contactListBuilder, "  - First Name: %s\n", contact.FirstName)
			fmt.Fprintf(&contactListBuilder, "  - Full Name: %s\n", contact.FullName)
			fmt.Fprintf(&contactListBuilder, "  - Push Name: %s\n", contact.PushName)
			fmt.Fprintf(&contactListBuilder, "  - JID/ID/Number: %s\n", jid)
			contactListBuilder.WriteString("\n---\n")
		}
	}

	if err := h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(contactListBuilder.String()),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

func (h *Agents) ShowAgentScore(args CommandArgs) {
	cmd := RegisteredCommands().ShowAgentScore
	rawArgs := strings.TrimSpace(strings.TrimPrefix(args.Text, cmd.Command))
	parts := strings.Fields(rawArgs)
	chat := args.Evt.Info.Chat.String()

	if len(parts) == 0 {
		h.sendText(chat, "Usage:\n"+
			"  /show-agent-score <agent> [count]   (default 10)\n"+
			"  /show-agent-score <agent|all> clear\n"+
			"  /show-agent-score <agent|all> export\n"+
			"Agents: main, reply, research, code ('all' only for clear/export)\n"+
			"Example: /show-agent-score reply-agent 10")
		return
	}

	agentSpec := normalizeAgentName(parts[0])
	action := ""
	count := 10
	if len(parts) >= 2 {
		switch strings.ToLower(parts[1]) {
		case "clear":
			action = "clear"
		case "export":
			action = "export"
		default:
			if n, err := strconv.Atoi(parts[1]); err == nil && n > 0 {
				count = n
			}
		}
	}

	validAgents := map[string]bool{"main": true, "reply": true, "research": true, "code": true}
	switch action {
	case "clear":
		if agentSpec != "all" && !validAgents[agentSpec] {
			h.sendText(chat, fmt.Sprintf("Invalid agent '%s'. Expected one of: all, main, reply, research, code.", parts[0]))
			return
		}
		h.clearScoring(chat, agentSpec)
	case "export":
		if agentSpec != "all" && !validAgents[agentSpec] {
			h.sendText(chat, fmt.Sprintf("Invalid agent '%s'. Expected one of: all, main, reply, research, code.", parts[0]))
			return
		}
		h.exportScoring(chat, agentSpec, count)
	default:
		if !validAgents[agentSpec] {
			h.sendText(chat, fmt.Sprintf("Invalid agent '%s'. Expected one of: main, reply, research, code.", parts[0]))
			return
		}
		h.showScoringReport(chat, agentSpec, count)
	}
}

// showScoringReport fetches and renders the scored report for one agent.
func (h *Agents) showScoringReport(chat, agentName string, count int) {
	h.sendText(chat, fmt.Sprintf("ℹ️ Fetching last %d logs for agent '%s'...", count, agentName))

	report, err := h.chatCompleter.GetAgentScore(context.Background(), agentName, count)
	if err != nil {
		h.sendText(chat, fmt.Sprintf("Failed to get agent score: %s", err.Error()))
		return
	}
	h.sendText(chat, formatAgentScore(report))
}

// clearScoring deletes scoring data for an agent (or all) and confirms.
func (h *Agents) clearScoring(chat, agentSpec string) {
	deleted, err := h.chatCompleter.ClearAgentScore(context.Background(), agentSpec)
	if err != nil {
		h.sendText(chat, fmt.Sprintf("Failed to clear scoring data: %s", err.Error()))
		return
	}
	h.sendText(chat, fmt.Sprintf("🧹 Cleared %d scoring log(s) for '%s'.", deleted, agentSpec))
}

// exportScoring sends the raw scoring data (user input + AI output + every
// indicator) as a JSON file, then deletes the temp file so nothing is left.
func (h *Agents) exportScoring(chat, agentSpec string, count int) {
	rawJSON, err := h.chatCompleter.GetAgentScoreRaw(context.Background(), agentSpec, count)
	if err != nil {
		h.sendText(chat, fmt.Sprintf("Failed to export scoring data: %s", err.Error()))
		return
	}

	tmp, err := os.CreateTemp("", "scoring_*.json")
	if err != nil {
		h.sendText(chat, fmt.Sprintf("Failed to create temp file: %s", err.Error()))
		return
	}
	tmpPath := tmp.Name()
	defer os.Remove(tmpPath) // always clean up, even on send failure

	if _, err := tmp.Write(rawJSON); err != nil {
		tmp.Close()
		h.sendText(chat, fmt.Sprintf("Failed to write export: %s", err.Error()))
		return
	}
	tmp.Close()

	caption := fmt.Sprintf("Raw scoring data: %s (%d logs)", agentSpec, count)
	if err := h.waclient.SendFile(context.Background(), chat, tmpPath, caption); err != nil {
		log.Printf("failed to send scoring export file: %v", err)
		h.sendText(chat, fmt.Sprintf("Failed to send file: %s", err.Error()))
	}
}

// sendText sends a plain WhatsApp text reply (best-effort, logs on failure).
func (h *Agents) sendText(chat, text string) {
	if err := h.waclient.SendText(context.Background(), chat, &waE2E.Message{
		Conversation: proto.String(text),
	}); err != nil {
		log.Printf("failed to send reply message: %v", err)
	}
}

// normalizeAgentName maps a command argument (e.g. "reply-agent") to the
// canonical agent name stored on scoring documents ("reply").
func normalizeAgentName(raw string) string {
	name := strings.ToLower(strings.TrimSpace(raw))
	name = strings.TrimSuffix(name, "-agent")
	return name
}

// formatScore renders a nullable score, or "n/a" when it was not computable.
func formatScore(v *float64) string {
	if v == nil {
		return "n/a"
	}
	return fmt.Sprintf("%.3f", *v)
}

// truncateQuestion shortens a question for the WhatsApp table (rune-safe).
func truncateQuestion(s string, n int) string {
	s = strings.TrimSpace(s)
	runes := []rune(s)
	if len(runes) <= n {
		return s
	}
	return string(runes[:n]) + "..."
}

// formatAgentScore renders the scoring report as a WhatsApp-friendly table.
func formatAgentScore(r *ports.AgentScoreReport) string {
	if r == nil {
		return "No scoring data."
	}

	var b strings.Builder
	fmt.Fprintf(&b, "📊 *Agent Score Report: %s* (%d logs)\n", r.AgentName, r.Count)
	b.WriteString("------------------------------------------\n")
	if len(r.Logs) == 0 {
		b.WriteString("(no logs captured yet)\n")
	} else {
		for i, l := range r.Logs {
			fmt.Fprintf(&b, "[#%d] faith=%s cos=%s aspects=%s lat=%s len=%s tools=%s\n",
				i+1,
				formatScore(l.RAGASFaithfulness),
				formatScore(l.CosineSimilarity),
				formatAspectPass(l.Aspects),
				formatMs(l.LatencyMs),
				formatLen(l.ResponseLength),
				formatCount(l.ToolCallCount),
			)
			fmt.Fprintf(&b, "      Q: %s\n", truncateQuestion(l.Question, 50))
		}
	}
	b.WriteString("------------------------------------------\n")
	avg := r.Averages
	fmt.Fprintf(&b, "Avg RAGAS Faithfulness: %s\n", formatScore(avg.RAGASFaithfulness))
	fmt.Fprintf(&b, "Avg Cosine Similarity:  %s\n", formatScore(avg.CosineSimilarity))
	fmt.Fprintf(&b, "Aspects pass-rate: %s\n", formatAspectsAvg(avg.Aspects))
	fmt.Fprintf(&b, "Avg Latency: %s | Avg Length: %s | Avg Tools: %s\n",
		formatMs(avg.LatencyMs), formatLen(avg.ResponseLength), formatCount(avg.ToolCallCount))
	return b.String()
}

// aspectOrder keeps aspect output stable across logs.
var aspectOrder = []string{"courtesy", "language_match", "conciseness", "scope_adherence"}

// formatAspectPass renders "pass/total" for a single log's aspect verdicts.
func formatAspectPass(aspects map[string]*int) string {
	if len(aspects) == 0 {
		return "n/a"
	}
	pass, total := 0, 0
	for _, v := range aspects {
		if v == nil {
			continue
		}
		total++
		if *v == 1 {
			pass++
		}
	}
	if total == 0 {
		return "n/a"
	}
	return fmt.Sprintf("%d/%d", pass, total)
}

// formatAspectsAvg renders each aspect's average as a percentage.
func formatAspectsAvg(aspects map[string]*float64) string {
	if len(aspects) == 0 {
		return "n/a"
	}
	var parts []string
	for _, name := range aspectOrder {
		v, ok := aspects[name]
		if !ok {
			continue
		}
		if v == nil {
			parts = append(parts, name+" n/a")
		} else {
			parts = append(parts, fmt.Sprintf("%s %.0f%%", name, *v*100))
		}
	}
	if len(parts) == 0 {
		for name, v := range aspects {
			if v == nil {
				parts = append(parts, name+" n/a")
			} else {
				parts = append(parts, fmt.Sprintf("%s %.0f%%", name, *v*100))
			}
		}
	}
	return strings.Join(parts, " | ")
}

func formatMs(v *float64) string {
	if v == nil {
		return "n/a"
	}
	return fmt.Sprintf("%.0fms", *v)
}

func formatLen(v *float64) string {
	if v == nil {
		return "n/a"
	}
	return fmt.Sprintf("%.0fch", *v)
}

func formatCount(v *float64) string {
	if v == nil {
		return "n/a"
	}
	return fmt.Sprintf("%.1f", *v)
}
