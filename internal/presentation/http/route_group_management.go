package route

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/gin-gonic/gin"
)

const MANAGEMENT_PATH string = "/management"

type groupParticipantsRequest struct {
	GroupJID string   `json:"group_jid" binding:"required"`
	Targets  []string `json:"targets" binding:"required"`
	Action   string   `json:"action" binding:"required"` // add, remove, promote, demote
}

type groupSettingsRequest struct {
	GroupJID  string  `json:"group_jid" binding:"required"`
	Name      *string `json:"name,omitempty"`
	Topic     *string `json:"topic,omitempty"`
	PhotoPath *string `json:"photo_path,omitempty"`
	Announce  *bool   `json:"announce,omitempty"`
	Locked    *bool   `json:"locked,omitempty"`
}

type groupInviteLinkRequest struct {
	GroupJID string `json:"group_jid" binding:"required"`
	Reset    bool   `json:"reset,omitempty"`
}

type groupLinkRequest struct {
	Link string `json:"link" binding:"required"`
}

type groupLeaveRequest struct {
	GroupJID string `json:"group_jid" binding:"required"`
}

type groupTimeoutRequest struct {
	GroupJID string `json:"group_jid" binding:"required"`
	UserJID  string `json:"user_jid" binding:"required"`
	Duration string `json:"duration,omitempty"` // e.g. 5m, 1h, 1d
	Reason   string `json:"reason,omitempty"`
}

type blockTargetRequest struct {
	Target string `json:"target" binding:"required"`
}

type muteChatRequest struct {
	ChatJID  string `json:"chat_jid" binding:"required"`
	Mute     bool   `json:"mute"`
	Duration string `json:"duration,omitempty"` // empty or "forever" -> 0
}

type deleteChatRequest struct {
	ChatJID string `json:"chat_jid" binding:"required"`
}

type setBotProfileNameRequest struct {
	Name string `json:"name" binding:"required"`
}

type sendPollRequest struct {
	ChatJID         string   `json:"chat_jid" binding:"required"`
	Question        string   `json:"question" binding:"required"`
	Options         []string `json:"options" binding:"required"`
	SelectableCount int      `json:"selectable_count,omitempty"`
}

func ensureBotIsGroupAdminHTTP(c *gin.Context, waClient ports.WhatsAppClient, groupJID string) bool {
	if waClient == nil {
		ErrorHTTPResp(c, http.StatusServiceUnavailable, "WhatsApp client unavailable")
		return false
	}
	detail, err := waClient.GetGroupInfo(context.Background(), groupJID)
	if err != nil || detail == nil {
		ErrorHTTPResp(c, http.StatusForbidden, fmt.Sprintf("unable to verify bot admin status in group %s: %v", groupJID, err))
		return false
	}
	if !detail.BotIsAdmin {
		ErrorHTTPResp(c, http.StatusForbidden, "AI Agent / bot bukan admin di grup ini; mekanisme CRUD management grup dinonaktifkan")
		return false
	}
	return true
}

func registerGroupAndChatRoutes(group *gin.RouterGroup, waClient ports.WhatsAppClient) {
	group.POST("/message/poll", func(c *gin.Context) {
		var req sendPollRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		selectable := req.SelectableCount
		if selectable <= 0 {
			selectable = 1
		}
		msgID, err := waClient.SendPoll(context.Background(), req.ChatJID, req.Question, req.Options, selectable)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to send poll: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "poll sent successfully", gin.H{
			"message_id":    msgID,
			"option_hashes": cfg_struct.BuildOptionHashMap(req.Options),
		})
	})
	group.GET("/groups", func(c *gin.Context) {
		groups, err := waClient.GetJoinedGroups(context.Background())
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to list groups: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "groups retrieved", groups)
	})

	group.GET("/group/info/:jid", func(c *gin.Context) {
		rawJID, err := url.PathUnescape(c.Param("jid"))
		if err != nil || strings.TrimSpace(rawJID) == "" {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid group jid")
			return
		}
		detail, err := waClient.GetGroupInfo(context.Background(), rawJID)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to get group info: %v", err))
			return
		}
		policy := cfg_struct.GetGroupPolicy(detail.JID)
		SuccessHTTPResp(c, http.StatusOK, "group detail retrieved", gin.H{
			"detail": detail,
			"policy": policy,
		})
	})

	group.POST("/group/participants", func(c *gin.Context) {
		var req groupParticipantsRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if !ensureBotIsGroupAdminHTTP(c, waClient, req.GroupJID) {
			return
		}
		report, err := waClient.UpdateGroupParticipants(context.Background(), req.GroupJID, req.Targets, req.Action)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to update participants: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "group participants updated", report)
	})

	group.PATCH("/group/settings", func(c *gin.Context) {
		var req groupSettingsRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if !ensureBotIsGroupAdminHTTP(c, waClient, req.GroupJID) {
			return
		}
		ctx := context.Background()
		applied := []string{}
		if req.Name != nil {
			if err := waClient.SetGroupName(ctx, req.GroupJID, *req.Name); err != nil {
				ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to set group name: %v", err))
				return
			}
			applied = append(applied, "name")
		}
		if req.Topic != nil {
			if err := waClient.SetGroupTopic(ctx, req.GroupJID, *req.Topic); err != nil {
				ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to set group topic: %v", err))
				return
			}
			applied = append(applied, "topic")
		}
		if req.PhotoPath != nil {
			if _, err := waClient.SetGroupPhoto(ctx, req.GroupJID, *req.PhotoPath); err != nil {
				ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to set group photo: %v", err))
				return
			}
			applied = append(applied, "photo")
		}
		if req.Announce != nil {
			if err := waClient.SetGroupAnnounce(ctx, req.GroupJID, *req.Announce); err != nil {
				ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to set announce mode: %v", err))
				return
			}
			applied = append(applied, "announce")
		}
		if req.Locked != nil {
			if err := waClient.SetGroupLocked(ctx, req.GroupJID, *req.Locked); err != nil {
				ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to set lock mode: %v", err))
				return
			}
			applied = append(applied, "locked")
		}
		SuccessHTTPResp(c, http.StatusOK, "group settings updated", gin.H{"applied": applied})
	})

	group.POST("/group/invite-link", func(c *gin.Context) {
		var req groupInviteLinkRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if !ensureBotIsGroupAdminHTTP(c, waClient, req.GroupJID) {
			return
		}
		link, err := waClient.GetGroupInviteLink(context.Background(), req.GroupJID, req.Reset)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to get invite link: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "invite link retrieved", gin.H{"link": link})
	})

	group.POST("/group/preview-link", func(c *gin.Context) {
		var req groupLinkRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		summary, err := waClient.GetGroupInfoFromLink(context.Background(), req.Link)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to preview group link: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "group link previewed", summary)
	})

	group.POST("/group/join", func(c *gin.Context) {
		var req groupLinkRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		jid, err := waClient.JoinGroupWithLink(context.Background(), req.Link)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to join group: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "joined group successfully", gin.H{"group_jid": jid})
	})

	group.POST("/group/leave", func(c *gin.Context) {
		var req groupLeaveRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if err := waClient.LeaveGroup(context.Background(), req.GroupJID); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to leave group: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "left group successfully", gin.H{"group_jid": req.GroupJID})
	})

	group.GET("/group/policy/:jid", func(c *gin.Context) {
		rawJID, err := url.PathUnescape(c.Param("jid"))
		if err != nil || strings.TrimSpace(rawJID) == "" {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid group jid")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "group policy retrieved", cfg_struct.GetGroupPolicy(rawJID))
	})

	group.PUT("/group/policy/:jid", func(c *gin.Context) {
		rawJID, err := url.PathUnescape(c.Param("jid"))
		if err != nil || strings.TrimSpace(rawJID) == "" {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid group jid")
			return
		}
		if !ensureBotIsGroupAdminHTTP(c, waClient, rawJID) {
			return
		}
		var req cfg_struct.GroupPolicyDB
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		req.GroupJID = rawJID
		updated, err := cfg_struct.UpsertGroupPolicy(req)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to save group policy: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "group policy saved", updated)
	})

	group.POST("/group/timeout", func(c *gin.Context) {
		var req groupTimeoutRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if !ensureBotIsGroupAdminHTTP(c, waClient, req.GroupJID) {
			return
		}
		dur, err := cfg_struct.ParseNaturalDuration(req.Duration)
		if err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, err.Error())
			return
		}
		policy := cfg_struct.GetGroupPolicy(req.GroupJID)
		expiresAt := time.Now().Add(dur).Unix()
		updatedList := make([]cfg_struct.GroupTimeoutEntry, 0, len(policy.Timeouts)+1)
		for _, item := range policy.Timeouts {
			if !strings.EqualFold(item.UserJID, req.UserJID) {
				updatedList = append(updatedList, item)
			}
		}
		updatedList = append(updatedList, cfg_struct.GroupTimeoutEntry{
			UserJID:   req.UserJID,
			ExpiresAt: expiresAt,
			Reason:    req.Reason,
		})
		policy.Timeouts = updatedList
		saved, err := cfg_struct.UpsertGroupPolicy(policy)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to add timeout: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "timeout added", saved)
	})

	group.DELETE("/group/timeout", func(c *gin.Context) {
		var req groupTimeoutRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if !ensureBotIsGroupAdminHTTP(c, waClient, req.GroupJID) {
			return
		}
		policy := cfg_struct.GetGroupPolicy(req.GroupJID)
		if strings.EqualFold(req.UserJID, "all") {
			policy.Timeouts = []cfg_struct.GroupTimeoutEntry{}
		} else {
			filtered := make([]cfg_struct.GroupTimeoutEntry, 0, len(policy.Timeouts))
			for _, item := range policy.Timeouts {
				if !strings.EqualFold(item.UserJID, req.UserJID) {
					filtered = append(filtered, item)
				}
			}
			policy.Timeouts = filtered
		}
		saved, err := cfg_struct.UpsertGroupPolicy(policy)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to remove timeout: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "timeout updated", saved)
	})

	// Chat & Contact Management
	group.GET("/contact/blocklist", func(c *gin.Context) {
		list, err := waClient.GetBlocklist(context.Background())
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to get blocklist: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "blocklist retrieved", list)
	})

	group.POST("/contact/block", func(c *gin.Context) {
		var req blockTargetRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if err := waClient.BlockContact(context.Background(), req.Target); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to block contact: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "contact blocked", gin.H{"target": req.Target})
	})

	group.POST("/contact/unblock", func(c *gin.Context) {
		var req blockTargetRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if err := waClient.UnblockContact(context.Background(), req.Target); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to unblock contact: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "contact unblocked", gin.H{"target": req.Target})
	})

	group.POST("/chat/mute", func(c *gin.Context) {
		var req muteChatRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		var dur time.Duration
		if req.Mute && strings.TrimSpace(req.Duration) != "" && !strings.EqualFold(strings.TrimSpace(req.Duration), "forever") {
			parsed, err := cfg_struct.ParseNaturalDuration(req.Duration)
			if err != nil {
				ErrorHTTPResp(c, http.StatusBadRequest, err.Error())
				return
			}
			dur = parsed
		}
		if err := waClient.MuteChat(context.Background(), req.ChatJID, req.Mute, dur); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to update chat mute state: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "chat mute state updated", gin.H{"chat_jid": req.ChatJID, "mute": req.Mute})
	})

	group.POST("/chat/delete", func(c *gin.Context) {
		var req deleteChatRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if err := waClient.DeleteChat(context.Background(), req.ChatJID); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to delete chat: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "chat deleted", gin.H{"chat_jid": req.ChatJID})
	})

	group.PUT("/bot/profile-name", func(c *gin.Context) {
		var req setBotProfileNameRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if err := waClient.SetBotPushName(context.Background(), req.Name); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to update bot push name: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "bot push name updated", gin.H{"name": req.Name})
	})
}
