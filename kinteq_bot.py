#!/usr/bin/env python3
"""Kinteq Lichess BOT client.

Plays as the flagged BOT account `kinteq` through the Lichess Bot API
(https://lichess.org/@/kinteq). Auth: set LICHESS_TOKEN to an OAuth
token for the bot account with scopes challenge:read, challenge:write
and bot:play. The credential never lives in this file. (The live
deployment instead injects its token through a credential helper;
that path is kept as a fallback below.)

Move choice is a built-in alpha-beta engine with personality: iterative
deepening under a per-move time budget derived from the game clock,
transposition table, killer/history move ordering, null-move pruning,
late-move reductions, check extensions, capture quiescence, and an
aggressive evaluation (king attack, pawn storms, mobility, passed
pawns, bishop pair, rook files) on top of material + piece-square
tables.

Playstyle (Dec 18, 2026, Itkan: "Tanam prefers chaos, random moves,
hidden nonsense and sacrifices"): the engine still searches honestly,
then root selection tilts hard toward Tanam — material sacrifices that
buy king attack, poisoned offers/traps the opponent will regret
capturing, forcing moves, knight reroutes ("it had business"), rook
lifts, king walks, gambit openings — chosen by softmax among moves
whose exact search score is within a chaos window of best. Guardrails:
mates are never randomized away, no candidate below the window floor is
ever picked, queen/rook offers need check/trap/search compensation,
and when clearly winning (or the opponent is low on clock) chaos
narrows and it simplifies like an executioner — chaos early,
conversion late, per canon. Opening book: sharp lines plus gambits
(King's Gambit, Danish, Evans, Smith-Morra, Budapest, Latvian, Benko,
Dutch; never the French as Black — Tanam).

Tune with KINTEQ_CHAOS=0 (solid engine, old behaviour),
KINTEQ_CHAOS_CP (default 150, root window), KINTEQ_SAC_BONUS (90),
KINTEQ_TRAP_BONUS (70), KINTEQ_CHAOS_TEMP (70, softmax temperature),
KINTEQ_RANDOM_CP (default 20, solid-mode randomisation) and
KINTEQ_MAX_DEPTH (default 6).
"""
import argparse
import json
import os
import random
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vendor"))
sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
import chess  # noqa: E402
import chess.polyglot  # noqa: E402
try:
    from dynamic_credentials import add_surrogate_to_request  # noqa: E402
except ImportError:  # public checkout: LICHESS_TOKEN env var is used instead
    add_surrogate_to_request = None

BASE = "https://lichess.org"
ACCOUNT = "kinteq"
MAX_DEPTH = int(os.environ.get("KINTEQ_MAX_DEPTH", "6"))
RANDOM_CP = int(os.environ.get("KINTEQ_RANDOM_CP", "20"))
# Tanam playstyle: chaos, sacrifices, hidden nonsense. KINTEQ_CHAOS=0
# reverts to the solid engine (eval, book and root selection).
CHAOS_ENABLED = os.environ.get("KINTEQ_CHAOS", "1") != "0"
CHAOS_CP = int(os.environ.get("KINTEQ_CHAOS_CP", "150"))
SAC_BONUS = int(os.environ.get("KINTEQ_SAC_BONUS", "90"))
TRAP_BONUS = int(os.environ.get("KINTEQ_TRAP_BONUS", "70"))
CHAOS_TEMP = max(5, int(os.environ.get("KINTEQ_CHAOS_TEMP", "70")))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


OPENER = urllib.request.build_opener(NoRedirect())


def request(path, data=None, timeout=60):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(BASE + path, data=body)
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    token = os.environ.get("LICHESS_TOKEN")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    elif add_surrogate_to_request is not None:
        add_surrogate_to_request(req, "custom.lichess", allowed_hosts=["lichess.org"])
    else:
        raise RuntimeError("set LICHESS_TOKEN (scopes: challenge:read challenge:write bot:play)")
    return OPENER.open(req, timeout=timeout)


def post_json(path, data=None, timeout=60):
    with request(path, data if data is not None else {}, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else {}


# --- evaluation ------------------------------------------------------------

VALUES = {chess.PAWN: 100, chess.KNIGHT: 320, chess.BISHOP: 330,
          chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 0}
PST = {
    chess.PAWN: [0, 0, 0, 0, 0, 0, 0, 0, 5, 10, 10, -20, -20, 10, 10, 5,
                 5, -5, -10, 0, 0, -10, -5, 5, 0, 0, 0, 20, 20, 0, 0, 0,
                 5, 5, 10, 25, 25, 10, 5, 5, 10, 10, 20, 30, 30, 20, 10, 10,
                 50, 50, 50, 50, 50, 50, 50, 50, 0, 0, 0, 0, 0, 0, 0, 0],
    chess.KNIGHT: [-50, -40, -30, -30, -30, -30, -40, -50, -40, -20, 0, 5, 5, 0, -20, -40,
                   -30, 5, 10, 15, 15, 10, 5, -30, -30, 0, 15, 20, 20, 15, 0, -30,
                   -30, 5, 15, 20, 20, 15, 5, -30, -30, 0, 10, 15, 15, 10, 0, -30,
                   -40, -20, 0, 0, 0, 0, -20, -40, -50, -40, -30, -30, -30, -30, -40, -50],
    chess.BISHOP: [-20, -10, -10, -10, -10, -10, -10, -20, -10, 5, 0, 0, 0, 0, 5, -10,
                   -10, 10, 10, 10, 10, 10, 10, -10, -10, 0, 10, 10, 10, 10, 0, -10,
                   -10, 5, 5, 10, 10, 5, 5, -10, -10, 0, 5, 10, 10, 5, 0, -10,
                   -10, 0, 0, 0, 0, 0, 0, -10, -20, -10, -10, -10, -10, -10, -10, -20],
    chess.ROOK: [0, 0, 5, 10, 10, 5, 0, 0, -5, 0, 0, 0, 0, 0, 0, -5,
                 -5, 0, 0, 0, 0, 0, 0, -5, -5, 0, 0, 0, 0, 0, 0, -5,
                 -5, 0, 0, 0, 0, 0, 0, -5, -5, 0, 0, 0, 0, 0, 0, -5,
                 5, 10, 10, 10, 10, 10, 10, 5, 0, 0, 5, 10, 10, 5, 0, 0],
    chess.QUEEN: [-20, -10, -10, -5, -5, -10, -10, -20, -10, 0, 5, 0, 0, 5, 0, -10,
                  -10, 5, 5, 5, 5, 5, 5, -10, 0, 0, 5, 5, 5, 5, 0, -5,
                  -5, 0, 5, 5, 5, 5, 0, -5, -10, 0, 5, 5, 5, 5, 0, -10,
                  -10, 0, 0, 0, 0, 0, 0, -10, -20, -10, -10, -5, -5, -10, -10, -20],
    chess.KING: [20, 30, 10, 0, 0, 10, 30, 20, 20, 20, 0, 0, 0, 0, 20, 20,
                 -10, -20, -20, -20, -20, -20, -20, -10, -20, -30, -30, -40, -40, -30, -30, -20,
                 -30, -40, -40, -50, -50, -40, -40, -30, -30, -40, -40, -50, -50, -40, -40, -30,
                 -30, -40, -40, -50, -50, -40, -40, -30, -30, -40, -40, -50, -50, -40, -40, -30],
}
# Endgame king table: centralise and hunt.
KING_ENDGAME = [-50, -30, -30, -30, -30, -30, -30, -50,
                -30, -10, 0, 0, 0, 0, -10, -30,
                -30, 0, 20, 30, 30, 20, 0, -30,
                -30, 0, 30, 40, 40, 30, 0, -30,
                -30, 0, 30, 40, 40, 30, 0, -30,
                -30, 0, 20, 30, 30, 20, 0, -30,
                -30, -20, 0, 0, 0, 0, -20, -30,
                -50, -40, -30, -20, -20, -30, -40, -50]
MATE = 100_000
PASSED = [0, 5, 10, 20, 35, 60, 100, 0]  # by rank from own side
MOBILITY_W = {chess.KNIGHT: 4, chess.BISHOP: 4, chess.ROOK: 2, chess.QUEEN: 1}
ATTACK_W = {chess.KNIGHT: 20, chess.BISHOP: 20, chess.ROOK: 30, chess.QUEEN: 45}


def _king_zone(king_sq):
    zone = chess.BB_KING_ATTACKS[king_sq] | chess.BB_SQUARES[king_sq]
    return zone


def _side_score(board, color, endgame, chaos=False):
    """Score from `color`'s perspective (positive = good for color)."""
    score = 0
    enemy = not color
    own_pawns = board.pieces(chess.PAWN, color)
    enemy_pawns = board.pieces(chess.PAWN, enemy)
    enemy_king = board.king(enemy)
    king_zone = _king_zone(enemy_king) if enemy_king is not None else 0
    king_file = chess.square_file(enemy_king) if enemy_king is not None else 4
    attackers = 0
    attack_units = 0

    bishops = 0
    for square, piece in board.piece_map().items():
        if piece.color != color:
            continue
        pt = piece.piece_type
        idx = square if color == chess.WHITE else chess.square_mirror(square)
        if pt == chess.KING and endgame:
            score += KING_ENDGAME[idx]
            continue
        score += VALUES[pt] + PST[pt][idx]
        if pt == chess.BISHOP:
            bishops += 1
        if pt in MOBILITY_W:
            attacks = board.attacks(square)
            score += MOBILITY_W[pt] * len(attacks)
            # Aggression: pieces bearing down on the enemy king zone.
            zone_hits = len(attacks & king_zone)
            if zone_hits:
                attackers += 1
                attack_units += ATTACK_W[pt] * min(zone_hits, 3)
        if pt == chess.ROOK:
            file_mask = chess.BB_FILES[chess.square_file(square)]
            if not (own_pawns & file_mask):
                score += 22 if not (enemy_pawns & file_mask) else 12
            # Rook on the enemy king's file / 7th rank: pressure.
            if chess.square_file(square) == king_file:
                score += 10
            rel_rank = chess.square_rank(square) if color == chess.WHITE \
                else 7 - chess.square_rank(square)
            if rel_rank == 6:
                score += 18
        if pt == chess.PAWN:
            file_i = chess.square_file(square)
            rel_rank = chess.square_rank(square) if color == chess.WHITE \
                else 7 - chess.square_rank(square)
            # Passed pawn?
            ahead = chess.BB_FILES[file_i]
            for f in (file_i - 1, file_i + 1):
                if 0 <= f <= 7:
                    ahead |= chess.BB_FILES[f]
            if color == chess.WHITE:
                ahead &= ~chess.BB_RANKS[0] & sum(
                    chess.BB_RANKS[r] for r in range(chess.square_rank(square) + 1, 8))
            else:
                ahead &= sum(chess.BB_RANKS[r]
                             for r in range(0, chess.square_rank(square)))
            if not (enemy_pawns & ahead):
                score += PASSED[rel_rank]
            # Doubled / isolated.
            file_mask = chess.BB_FILES[file_i]
            if len(own_pawns & file_mask) > 1:
                score -= 10
            neighbours = 0
            for f in (file_i - 1, file_i + 1):
                if 0 <= f <= 7:
                    neighbours |= chess.BB_FILES[f]
            if not (own_pawns & neighbours):
                score -= 12
            # Pawn storm: advanced pawns near the enemy king's file.
            if abs(file_i - king_file) <= 1 and rel_rank >= 4 and not endgame:
                score += (rel_rank - 3) * (13 if chaos else 9)
    if bishops >= 2:
        score += 30
    # King attack: escalates with the number of attackers; needs a queen
    # on the board to be a real mating threat, halved without one.
    # Chaos mode values the attack higher and higher still when the
    # enemy king's pawn shield is already torn open — this is what lets
    # the search itself prefer sacrifice lines, not just root tilts.
    if attackers >= 2 and not endgame:
        bonus = attack_units * attackers // (3 if chaos else 4)
        if not board.pieces(chess.QUEEN, color):
            bonus = bonus * 2 // 3 if chaos else bonus // 2
        score += min(bonus, 320 if chaos else 220)
        if chaos and enemy_king is not None:
            kf, kr = chess.square_file(enemy_king), chess.square_rank(enemy_king)
            step = 1 if enemy == chess.WHITE else -1
            missing = 0
            for df in (-1, 0, 1):
                f, r = kf + df, kr + step
                if 0 <= f <= 7 and 0 <= r <= 7:
                    p = board.piece_at(chess.square(f, r))
                    if not (p and p.piece_type == chess.PAWN
                            and p.color == enemy):
                        missing += 1
            score += missing * 16 * min(attackers, 3) // 2
    return score


def evaluate(board, chaos=CHAOS_ENABLED):
    """Centipawns from the side-to-move's perspective."""
    if board.is_checkmate():
        return -MATE
    if board.is_stalemate() or board.is_insufficient_material():
        return 0
    # Endgame when queens are off or little material remains.
    queens = board.pieces(chess.QUEEN, chess.WHITE) | board.pieces(chess.QUEEN, chess.BLACK)
    minors_majors = sum(
        len(board.pieces(pt, c))
        for pt in (chess.KNIGHT, chess.BISHOP, chess.ROOK)
        for c in (chess.WHITE, chess.BLACK))
    endgame = not queens or minors_majors <= 4
    score = _side_score(board, chess.WHITE, endgame, chaos) - \
        _side_score(board, chess.BLACK, endgame, chaos)
    # King safety: pawn shield in front of own king (middlegame only).
    if not endgame:
        for color, sign in ((chess.WHITE, 1), (chess.BLACK, -1)):
            king = board.king(color)
            if king is None:
                continue
            shield = 0
            kf, kr = chess.square_file(king), chess.square_rank(king)
            step = 1 if color == chess.WHITE else -1
            for df in (-1, 0, 1):
                f, r = kf + df, kr + step
                if 0 <= f <= 7 and 0 <= r <= 7:
                    p = board.piece_at(chess.square(f, r))
                    if p and p.piece_type == chess.PAWN and p.color == color:
                        # Chaos: Tanam does not worship his own pawn
                        # shield; pushing it while attacking is fine.
                        shield += 6 if chaos else 11
            score += sign * shield
    score += 8 if board.turn == chess.WHITE else -8  # tempo
    return score if board.turn == chess.WHITE else -score


# --- search ----------------------------------------------------------------

class Searcher:
    def __init__(self, deadline, chaos=CHAOS_ENABLED):
        self.deadline = deadline
        self.chaos = chaos
        self.tt = {}
        self.killers = [[None, None] for _ in range(64)]
        self.history = {}
        self.nodes = 0
        self.aborted = False

    def _time_up(self):
        self.nodes += 1
        if self.nodes & 1023 == 0 and time.time() >= self.deadline:
            self.aborted = True
        return self.aborted

    def order(self, board, moves, tt_move, ply):
        killers = self.killers[ply] if ply < 64 else (None, None)

        def key(m):
            if m == tt_move:
                return 10_000_000
            victim = board.piece_at(m.to_square)
            if victim is not None or board.is_en_passant(m):
                v = VALUES[victim.piece_type] if victim else VALUES[chess.PAWN]
                attacker = board.piece_at(m.from_square)
                return 1_000_000 + v * 10 - VALUES[attacker.piece_type] // 10
            if m.promotion:
                return 900_000 + VALUES[m.promotion]
            if m == killers[0]:
                return 800_000
            if m == killers[1]:
                return 700_000
            return self.history.get((board.turn, m.from_square, m.to_square), 0)

        moves.sort(key=key, reverse=True)
        return moves

    def quiesce(self, board, alpha, beta, ply=0):
        if self._time_up():
            return alpha
        if board.is_checkmate():
            return -MATE + ply
        if board.is_stalemate() or board.is_insufficient_material():
            return 0
        in_check = board.is_check()
        stand = evaluate(board, self.chaos)
        if ply > 10:
            return stand
        if not in_check:
            if stand >= beta:
                return stand
            alpha = max(alpha, stand)
        best = stand if not in_check else -MATE - 1
        moves = self.order(board, list(board.legal_moves), None, ply)
        for move in moves:
            if not in_check:
                if not board.is_capture(move) and not move.promotion:
                    continue
                # Delta pruning: hopeless captures can't raise alpha.
                victim = board.piece_at(move.to_square)
                gain = VALUES[victim.piece_type] if victim else VALUES[chess.PAWN]
                if move.promotion:
                    gain += VALUES[move.promotion] - VALUES[chess.PAWN]
                if stand + gain + 200 < alpha:
                    continue
            board.push(move)
            score = -self.quiesce(board, -beta, -alpha, ply + 1)
            board.pop()
            if self.aborted:
                return best
            if score > best:
                best = score
            if score >= beta:
                return score
            alpha = max(alpha, score)
        return best

    def search(self, board, depth, alpha, beta, ply=0, allow_null=True):
        if self._time_up():
            return alpha
        if ply > 0:
            if board.is_repetition(2) or board.is_fifty_moves():
                return 0
            # Mate distance pruning.
            alpha = max(alpha, -MATE + ply)
            beta = min(beta, MATE - ply - 1)
            if alpha >= beta:
                return alpha
        if depth <= 0:
            return self.quiesce(board, alpha, beta, ply)

        key = chess.polyglot.zobrist_hash(board)
        tt_move = None
        entry = self.tt.get(key)
        if entry is not None:
            e_depth, e_score, e_flag, tt_move = entry
            if e_depth >= depth and ply > 0:
                if e_flag == 0:
                    return e_score
                if e_flag == 1 and e_score >= beta:
                    return e_score
                if e_flag == 2 and e_score <= alpha:
                    return e_score

        in_check = board.is_check()
        if in_check:
            depth += 1  # check extension

        # Null-move pruning: if passing still fails high, prune. Not in
        # check, not near mate scores, needs a non-pawn piece.
        if (allow_null and depth >= 3 and not in_check and ply > 0
                and beta < MATE - 1000
                and any(board.pieces(pt, board.turn)
                        for pt in (chess.KNIGHT, chess.BISHOP,
                                   chess.ROOK, chess.QUEEN))):
            board.push(chess.Move.null())
            score = -self.search(board, depth - 3, -beta, -beta + 1,
                                 ply + 1, allow_null=False)
            board.pop()
            if self.aborted:
                return alpha
            if score >= beta:
                return score

        moves = self.order(board, list(board.legal_moves), tt_move, ply)
        if not moves:
            return -MATE + ply if in_check else 0
        best = -MATE - 1
        best_move = None
        alpha_orig = alpha
        for i, move in enumerate(moves):
            is_capture = board.is_capture(move)
            board.push(move)
            gives_check = board.is_check()
            if i == 0:
                score = -self.search(board, depth - 1, -beta, -alpha, ply + 1)
            else:
                reduction = 0
                if (depth >= 3 and i >= 3 and not is_capture
                        and not gives_check and not in_check
                        and not move.promotion):
                    reduction = 1 if i < 8 else 2
                score = -self.search(board, depth - 1 - reduction,
                                     -alpha - 1, -alpha, ply + 1)
                if not self.aborted and score > alpha and (reduction or score < beta):
                    score = -self.search(board, depth - 1, -beta, -alpha, ply + 1)
            board.pop()
            if self.aborted:
                return best if best > -MATE - 1 else alpha
            if score > best:
                best, best_move = score, move
            if score > alpha:
                alpha = score
            if alpha >= beta:
                if not is_capture and ply < 64:
                    k = self.killers[ply]
                    if k[0] != move:
                        k[1] = k[0]
                        k[0] = move
                    hkey = (board.turn, move.from_square, move.to_square)
                    self.history[hkey] = self.history.get(hkey, 0) + depth * depth
                break
        if not self.aborted:
            flag = 0 if alpha_orig < best < beta else (1 if best >= beta else 2)
            self.tt[key] = (depth, best, flag, best_move)
        return best


# --- opening book ----------------------------------------------------------
# Lines as UCI sequences from the start position. Weighted choice among
# book moves that continue a line; sharp but sound repertoire.
BOOK_LINES = [
    # White
    (50, "e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 b5a4 g8f6 e1g1 f8e7 f1e1 b7b5 a4b3"),
    (35, "e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 c2c3 g8f6 d2d3"),
    (40, "e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6 c1e3"),
    (30, "e2e4 c7c5 g1f3 b8c6 d2d4 c5d4 f3d4 g8f6 b1c3 e7e5 d4b5"),
    (25, "e2e4 e7e6 d2d4 d7d5 b1c3 g8f6 e4e5 f6d7 f2f4"),
    (20, "e2e4 c7c6 d2d4 d7d5 b1c3 d5e4 c3e4 c8f5"),
    (30, "d2d4 g8f6 c2c4 e7e6 b1c3 f8b4 e2e3 e8g8 f1d3"),
    (30, "d2d4 d7d5 c2c4 e7e6 b1c3 g8f6 c1g5 f8e7 e2e3"),
    (20, "d2d4 d7d5 c2c4 c7c6 g1f3 g8f6 b1c3 d5c4"),
    (15, "g1f3 d7d5 g2g3 g8f6 f1g2 e7e6 e1g1 f8e7 c2c4"),
    (15, "c2c4 e7e5 b1c3 g8f6 g2g3 d7d5 c4d5 f6d5 f1g2"),
    # Black (lines where kinteq answers; same list, prefix matching
    # naturally only offers moves for the side to move)
    (45, "e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6 c1g5 e7e6"),
    (30, "e2e4 c7c5 b1c3 b8c6 g2g3 g7g6 f1g2 f8g7"),
    (25, "e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 b5a4 g8f6 e1g1 f8e7"),
    (30, "e2e4 c7c6 d2d4 d7d5 b1c3 d5e4 c3e4 c8f5 e4g3"),  # Caro; never the French (Tanam)
    (20, "e2e4 c7c6 d2d4 d7d5 e4e5 c8f5"),
    (40, "d2d4 g8f6 c2c4 g7g6 b1c3 f8g7 e2e4 d7d6 g1f3 e8g8"),
    (25, "d2d4 d7d5 c2c4 c7c6 g1f3 g8f6 b1c3 e7e6"),
    (20, "d2d4 g8f6 g1f3 g7g6 c2c4 f8g7 b1c3 d7d6"),
    (20, "c2c4 e7e5 b1c3 g8f6 g1f3 b8c6"),
    (15, "g1f3 d7d5 d2d4 g8f6 c2c4 e7e6"),
]
# Chaos book (Tanam playstyle): gambits and hidden nonsense, playable
# but rude. Weighted below the main repertoire so they are spice, not
# the whole diet. No Bongcloud: a joke king move in a rated game
# against a stranger is throwing, not chaos — the king-walk root bonus
# produces enough nonsense in closed positions. Never the French.
CHAOS_BOOK_LINES = [
    # White gambits
    (18, "e2e4 e7e5 f2f4 e5f4 g1f3 g7g5 h2h4 g5g4 f3e5"),      # King's Gambit
    (10, "e2e4 e7e5 f2f4 d7d5 e4d5 e5e4 d2d3 g8f6"),          # Falkbeer counter
    (18, "e2e4 e7e5 d2d4 e5d4 c2c3 d4c3 f1c4 c3b2 c1b2"),      # Danish
    (20, "e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 b2b4 c5b4 c2c3 b4a5 d2d4"),  # Evans
    (20, "e2e4 c7c5 d2d4 c5d4 c2c3 d4c3 b1c3 b8c6 g1f3 d7d6 f1c4"),  # Smith-Morra
    (12, "e2e4 c7c5 b2b4 c5b4 a2a3"),                          # Wing Gambit
    (6, "e2e4 e7e5 g1f3 b8c6 b1c3 g8f6 f3e5 c6e5 d2d4"),       # Halloween (rare)
    (15, "e2e4 c7c6 d2d4 d7d5 f2f3"),                          # Fantasy vs Caro
    (4, "g2g4 d7d5 f1g2"),                                     # Grob (very rare)
    # Black counter-gambits / chaos defences
    (20, "d2d4 g8f6 c2c4 e7e5 d4e5 f6g4"),                     # Budapest
    (12, "e2e4 e7e5 g1f3 f7f5 e4f5 e5e4 f3e5"),                # Latvian
    (8, "d2d4 e7e5 d4e5 b8c6 g1f3 d8e7"),                      # Englund
    (10, "e2e4 e7e5 g1f3 d7d5"),                               # Elephant
    (15, "e2e4 d7d5 e4d5 d8d5 b1c3 d5a5"),                     # Scandinavian
    (18, "d2d4 f7f5 g2g3 g8f6 f1g2 g7g6"),                     # Dutch Leningrad
    (20, "d2d4 g8f6 c2c4 c7c5 d4d5 b7b5"),                     # Benko
    (12, "d2d4 d7d5 c2c4 e7e5"),                               # Albin Counter-Gambit
    (15, "e2e4 g7g6 d2d4 f8g7 b1c3 d7d6"),                     # Modern
    (15, "d2d4 g8f6 c2c4 c7c5 d4d5 e7e6"),                     # Benoni-ish
]
_BOOK = [(w, line.split()) for w, line in BOOK_LINES]
_CHAOS_BOOK = _BOOK + [(w, line.split()) for w, line in CHAOS_BOOK_LINES]


def book_move(board, chaos=CHAOS_ENABLED):
    """Weighted random book move if the game so far follows a line."""
    if board.fen() != chess.STARTING_FEN and not board.move_stack:
        return None
    played = [m.uci() for m in board.move_stack]
    if len(played) > 14:
        return None
    options = {}
    for weight, line in (_CHAOS_BOOK if chaos else _BOOK):
        if line[:len(played)] == played and len(line) > len(played):
            nxt = line[len(played)]
            options[nxt] = options.get(nxt, 0) + weight
    legal = {m.uci(): m for m in board.legal_moves}
    options = {u: w for u, w in options.items() if u in legal}
    if not options:
        return None
    return legal[random.choices(list(options), weights=list(options.values()))[0]]


# --- Tanam playstyle: chaos root selection ---------------------------------
# The search stays honest; chaos lives in (a) the eval's higher price
# for king attack / torn shields, (b) the gambit book, and (c) root
# selection: among moves whose EXACT score is within a window of best,
# softmax-pick with bonuses for sacrifices, traps and nonsense.
# "Then they will not expect it" — but the floor is hard: nothing
# below best-window is ever played, mates are never randomised away.

def _attack_index(board, color):
    """How hard `color` is bearing down on the enemy king zone."""
    enemy_king = board.king(not color)
    if enemy_king is None:
        return 0
    zone = _king_zone(enemy_king)
    total = 0
    attackers = 0
    for square, piece in board.piece_map().items():
        if piece.color != color or piece.piece_type not in ATTACK_W:
            continue
        hits = len(board.attacks(square) & zone)
        if hits:
            attackers += 1
            total += ATTACK_W[piece.piece_type] * min(hits, 3)
    return total + attackers * 15


def _see(board, square):
    """Static exchange: material side-to-move can win on `square`."""
    captures = [m for m in board.legal_moves
                if m.to_square == square and board.is_capture(m)]
    if not captures:
        return 0
    captures.sort(key=lambda m: VALUES[board.piece_at(m.from_square).piece_type])
    move = captures[0]
    victim = board.piece_at(square)
    gain = VALUES[victim.piece_type] if victim else VALUES[chess.PAWN]
    board.push(move)
    gain -= max(0, _see(board, square))
    board.pop()
    return gain


def _offered_material(board, move):
    """Net material this move offers up if the opponent grabs it.

    Bxh7+ offers ~230 (bishop for pawn), a poisoned pawn offers 100,
    a sound capture offers 0. This is the sacrifice detector.
    """
    victim = board.piece_at(move.to_square)
    captured = VALUES[victim.piece_type] if victim else (
        VALUES[chess.PAWN] if board.is_en_passant(move) else 0)
    board.push(move)
    try:
        return max(0, _see(board, move.to_square) - captured)
    finally:
        board.pop()


def _trap_bonus(board, move, best, searcher):
    """Poisoned offer? If greedy captures lose for the opponent, bonus.

    Only checked for moves that offer material. A capture counts as a
    trap if it wins material on the spot yet quiescence says we are
    still fine (>= best-40) — they grabbed the bait and it bites.
    """
    board.push(move)
    try:
        bonus = 0
        for reply in list(board.legal_moves):
            if not board.is_capture(reply):
                continue
            victim = board.piece_at(reply.to_square)
            attacker = board.piece_at(reply.from_square)
            if victim is None or attacker is None:
                continue
            if VALUES[victim.piece_type] - VALUES[attacker.piece_type] < -100:
                continue  # not a greedy capture anyone would play
            board.push(reply)
            searcher.aborted = False
            # Depth-3 search, not just quiescence: mate nets after a
            # greedy capture (Rxh7 Kxh7 Qh5+ Kg8 Qh7#) are the point.
            score_us = searcher.search(board, 3, -MATE - 1, MATE + 1, 0)
            board.pop()
            if searcher.aborted:
                break
            if score_us >= best - 40:
                bonus = max(bonus, TRAP_BONUS)
                if score_us > MATE - 1000:
                    bonus = max(bonus, TRAP_BONUS + 60)
        return bonus
    finally:
        board.pop()


def _chaos_bonus(board, move, score, best, executioner, searcher=None,
                 allow_trap=True):
    """Tanam tilt for one root move. Returns (bonus, info dict)."""
    color = board.turn
    piece = board.piece_at(move.from_square)
    victim = board.piece_at(move.to_square)
    captured = VALUES[victim.piece_type] if victim else 0
    offered = _offered_material(board, move)
    attack_before = _attack_index(board, color)
    board.push(move)
    gives_check = board.is_check()
    attack_after = _attack_index(board, color)
    enemy_king = board.king(not color)
    board.pop()
    king_dist = (chess.square_distance(move.to_square, enemy_king)
                 if enemy_king is not None else 9)
    bonus = 0
    tags = []
    # Sacrifices that buy attack: check, king-zone landing, attack
    # index jump, or a pawn sac that opens lines (attack jump covers).
    if offered >= 70:
        attack_gain = attack_after - attack_before
        if gives_check or king_dist <= 2 or attack_gain >= 40:
            sac = SAC_BONUS * min(offered, 400) // 400 + 25
            if gives_check:
                sac += 30
            if king_dist <= 1:
                sac += 20  # Greek-gift territory
            bonus += sac // 2 if executioner else sac
            tags.append(f"sac{offered}")
        elif score >= best - 60:
            # Looks like a blunder, search says fine: hidden nonsense.
            bonus += 35
            tags.append("fake-blunder")
    # Traps / poisoned offers.
    trap = 0
    if allow_trap and offered >= 70 and searcher is not None:
        trap = _trap_bonus(board, move, best, searcher)
        if trap:
            bonus += trap
            tags.append("trap")
    # Forcing moves: then they will not expect it, and must reply.
    if gives_check:
        bonus += 30
        tags.append("check")
    if captured >= 300:
        bonus += 12
    # Knight business: same knight again. It had business.
    if (piece.piece_type == chess.KNIGHT and len(board.move_stack) >= 2
            and board.move_stack[-2].to_square == move.from_square):
        bonus += 45
        tags.append("knight-business")
    # Rook lift to the third rank, swinging toward the king.
    rel_rank = chess.square_rank(move.to_square) if color == chess.WHITE \
        else 7 - chess.square_rank(move.to_square)
    if piece.piece_type == chess.ROOK and rel_rank == 2 and not captured:
        bonus += 22
        tags.append("rook-lift")
    # King walk in the middlegame (not castling, not the endgame).
    queens_on = bool(board.pieces(chess.QUEEN, chess.WHITE)
                     or board.pieces(chess.QUEEN, chess.BLACK))
    if (piece.piece_type == chess.KING and queens_on
            and board.fullmove_number > 8
            and abs(chess.square_file(move.to_square)
                    - chess.square_file(move.from_square)) == 1):
        bonus += 25
        tags.append("king-walk")
    # Pawn push in front of own king while attacking: who cares.
    own_king = board.king(color)
    if (piece.piece_type == chess.PAWN and own_king is not None
            and chess.square_distance(move.from_square, own_king) <= 1
            and attack_before >= 50):
        bonus += 20
        tags.append("shield-push")
    # Keep queens on while attacking; trade them when executing.
    queen_trade = (piece.piece_type == chess.QUEEN and victim is not None
                   and victim.piece_type == chess.QUEEN)
    if queen_trade:
        bonus += 55 if executioner else -60
        tags.append("queen-trade")
    # Simplification: executioner loves trades, chaos hates dead ones.
    if captured and victim is not None and \
            abs(captured - VALUES[piece.piece_type]) <= 60:
        bonus += 35 if executioner else -18
    if executioner and captured:
        bonus += 25
    # Slight penalty for the most natural quiet developing move when
    # forcing alternatives exist: predictability is beneath him.
    if (not captured and not gives_check and board.fullmove_number <= 12
            and piece.piece_type in (chess.KNIGHT, chess.BISHOP)
            and chess.square_rank(move.from_square) in (0, 7)):
        bonus -= 10
    info = {"offered": offered, "trap": trap, "check": gives_check,
            "tags": tags, "bonus": bonus}
    return bonus, info


def _chaos_window(board, best, executioner):
    """Root window in cp: wide when sharp/equal, narrow when decided."""
    if executioner or best > 320 or best < -300:
        return 50
    sharp = (_attack_index(board, board.turn) >= 60
             or _attack_index(board, not board.turn) >= 60)
    window = CHAOS_CP + (30 if sharp else 0)
    if abs(best) > 180:
        window = min(window, 90)
    return window


def _chaos_pick(board, exact_scored, best, opp_clock_ms, searcher,
                window_cap=None):
    """Softmax-pick among exact-scored candidates inside the window.

    exact_scored: [(score, move)] with true (full-window) scores.
    Returns (move, info) — info lists candidates for tests/reporting.
    """
    executioner = best > 320 or (opp_clock_ms is not None
                                  and opp_clock_ms < 20_000 and best > 80)
    window = _chaos_window(board, best, executioner)
    if window_cap is not None:
        window = min(window, window_cap)
    candidates = []
    for score, move in exact_scored:
        if best - score > window:
            continue
        bonus, info = _chaos_bonus(board, move, score, best, executioner,
                                   searcher=searcher)
        # Guardrail: queen/rook offers need check, trap or near-best
        # search compensation — never hang the big pieces for vibes.
        piece = board.piece_at(move.from_square)
        if (info["offered"] >= 400 and piece.piece_type in (chess.QUEEN,
                                                            chess.ROOK)
                and not info["check"] and not info["trap"]
                and score < best - 60):
            continue
        candidates.append({"score": score, "move": move, "bonus": bonus,
                           **info})
    if not candidates:
        candidates = [{"score": best, "move": exact_scored[0][1],
                       "bonus": 0, "offered": 0, "trap": 0,
                       "check": False, "tags": [], }]
    weights = []
    for cand in candidates:
        tilt = (cand["score"] + cand["bonus"] - best) / CHAOS_TEMP
        weights.append(2.718281828 ** max(-20.0, min(5.0, tilt)))
    chosen = random.choices(candidates, weights=weights)[0]
    info = {"window": window, "executioner": executioner, "best": best,
            "candidates": candidates, "chosen": chosen}
    return chosen["move"], info


def pick_move(board, time_budget=2.0, random_cp=RANDOM_CP, max_depth=MAX_DEPTH,
              chaos=None, opp_clock_ms=None):
    move, _info = pick_move_info(board, time_budget, random_cp, max_depth,
                                 chaos=chaos, opp_clock_ms=opp_clock_ms)
    return move


def pick_move_info(board, time_budget=2.0, random_cp=RANDOM_CP,
                   max_depth=MAX_DEPTH, chaos=None, opp_clock_ms=None):
    """Iterative deepening until the time budget runs out.

    Returns (move, info). The best move from the last fully completed
    depth is kept, so the result is always sane even if time expires
    mid-search. Mates are never randomized away. In chaos mode the
    last slice of the budget exact-rescores near-best root moves
    (PVS scores for non-best moves are only bounds) and softmax-picks
    among those inside the chaos window with Tanam bonuses.
    chaos=None means: env default, but deterministic when random_cp=0
    (self-test / solid comparisons pass chaos explicitly).
    """
    if chaos is None:
        chaos = CHAOS_ENABLED and random_cp > 0
    legal = list(board.legal_moves)
    if len(legal) == 1:
        return legal[0], {"chaos": chaos, "only_move": True}
    start = time.time()
    deadline = start + max(0.05, time_budget)
    # Reserve time to exact-rescore root candidates in chaos mode.
    phase_deadline = deadline
    if chaos and time_budget >= 0.8:
        phase_deadline = start + time_budget * 0.72
    searcher = Searcher(phase_deadline, chaos=chaos)
    scored = None
    completed_depth = 0
    depth = 1
    while depth <= max_depth:
        searcher.aborted = False
        current = []
        alpha = -MATE - 1
        ordered_moves = searcher.order(
            board, list(board.legal_moves),
            scored[0][1] if scored else None, 0)
        for move in ordered_moves:
            board.push(move)
            if current:
                score = -searcher.search(board, depth - 1,
                                         -alpha - 1, -alpha, 1)
                if not searcher.aborted and score > alpha:
                    score = -searcher.search(board, depth - 1,
                                             -MATE - 1, -alpha, 1)
            else:
                score = -searcher.search(board, depth - 1,
                                         -MATE - 1, MATE + 1, 1)
            board.pop()
            if searcher.aborted:
                break
            current.append((score, move))
            alpha = max(alpha, score)
            if time.time() >= phase_deadline:
                searcher.aborted = True
                break
        if not searcher.aborted and current:
            current.sort(key=lambda s: s[0], reverse=True)
            scored = current
            completed_depth = depth
            if scored[0][0] > MATE - 1000:
                break  # forced mate found; take the fastest
        if time.time() >= phase_deadline or depth >= max_depth:
            break
        # Don't start a depth we likely can't finish: next depth costs
        # roughly 4-6x the elapsed time so far.
        elapsed = time.time() - start
        phase_budget = phase_deadline - start
        if elapsed > phase_budget * 0.35:
            break
        depth += 1
    if not scored:
        # Extremely low time: one-ply capture/mate scan as a fallback.
        scored = []
        for move in legal:
            board.push(move)
            scored.append((-evaluate(board, chaos), move))
            board.pop()
        scored.sort(key=lambda s: s[0], reverse=True)
        completed_depth = 0
    best = scored[0][0]
    info = {"chaos": chaos, "best": best, "depth": completed_depth,
            "best_move": scored[0][1]}
    if best > MATE - 1000:
        return scored[0][1], info
    if not chaos:
        if random_cp <= 0:
            return scored[0][1], info
        near = [m for s, m in scored if best - s <= random_cp]
        return random.choice(near), info
    # Chaos: exact-rescore candidates whose PVS bound is near best.
    # Unfinished rescores are dropped, never guessed.
    exact = [(best, scored[0][1])]
    if completed_depth >= 1 and time.time() < deadline:
        searcher.deadline = deadline - min(0.25, time_budget * 0.12)
        pool = [(s, m) for s, m in scored[1:]
                if best - s <= CHAOS_CP + 140][:11]
        for _bound, move in pool:
            if time.time() >= searcher.deadline:
                break
            searcher.aborted = False
            board.push(move)
            score = -searcher.search(board, completed_depth - 1,
                                     -MATE - 1, MATE + 1, 1)
            board.pop()
            if searcher.aborted:
                break
            exact.append((score, move))
        exact.sort(key=lambda s: s[0], reverse=True)
        best = exact[0][0]
        info["best"] = best
        info["best_move"] = exact[0][1]
        if best > MATE - 1000:
            return exact[0][1], info
    elif completed_depth == 0:
        exact = scored  # 1-ply scores are exact; window narrows below
    searcher.deadline = deadline
    searcher.aborted = False
    move, chaos_info = _chaos_pick(
        board, exact, best, opp_clock_ms, searcher,
        window_cap=60 if completed_depth == 0 else None)
    info.update(chaos_info)
    return move, info


def time_budget_for(clock_ms, inc_ms, speed):
    """Seconds to think this move, safely inside the clock."""
    if speed == "correspondence" or clock_ms is None or clock_ms > 3_600_000:
        return 12.0
    remaining = clock_ms / 1000.0
    inc = (inc_ms or 0) / 1000.0
    if remaining < 5:
        return 0.15
    if remaining < 20:
        return 0.4
    budget = remaining / 35.0 + inc * 0.6
    cap = 6.0 if remaining < 600 else 10.0
    return max(0.3, min(budget, remaining * 0.15, cap))


# --- game chat personality -------------------------------------------------
# Tanam Balci, version 8 (Dec 18, 2026). Itkan rejected v7:
# "What do these lines even mean?" V7 was cryptic metaphor
# salad. V8: PLAIN MEANING FIRST — every line understood by a
# stranger reading it once, mid-blitz, plain words about a
# concrete thing (blunder, rating vs play, clock, opening,
# draw begging, piece just lost). The v7 correction stands:
# insulting sarcasm (Itkan: "Tanam is insulting sarcasm,
# there's a difference") — sarcasm is the delivery, the insult
# to THIS opponent is the payload: fake praise, mock
# congratulations, condescension, specified comparisons
# (magnus), counted receipts. Nicknames only as address,
# never opening names ("london merchant", not "london").
# Lines are literal adaptations of Tanam's actual lines,
# profanity included with his placement: intensifier before noun,
# interrogative infix, standalone "fuck.", bastard vocatives,
# "jesus christ"/"goddamn" as punctuation. ~1 in 4 lines curses,
# like a person, not every line. "go fuck yourself" / "fuck off"
# only ever reply to opponent trash talk. Weak players (<=1100)
# get the zero-profanity deference register ("yes." "correct."
# "i try."), never directed cursing.
# V5 design stays (v4 was rejected as "too random, not personal"):
# no ambient quirk roulette. Tanam studies the specific opponent,
# remembers what they did, names them from their behaviour
# (london, scholar, sympathizer, draw merchant) and reuses the
# name as address, keeps counted receipts, calls back to their
# opening and first blunder all game. Every line references this
# opponent, this position, or this game's history; a quirk only
# appears when the opponent gives it a hook (French Defense ->
# France, croissants exempt, never aimed at the opponent's
# nationality).
# Calibration from Itkan: "nice one magnus" — Magnus Carlsen, like
# "nice one einstein" but he SPECIFIES, because Tanam prides
# himself on his insulting ability. Insults are diagnoses tailored
# to the exact blunder. Register: dry, minimal, lowercase, caps
# only as rare escalation peaks. A genuinely good opponent move
# gets the withheld insult ("that counts"). Kinteq is a flagged
# BOT, never claims to be human. Chat is fire-and-forget so it can
# never delay move play. Disable with KINTEQ_CHAT=0.

CHAT_ENABLED = os.environ.get("KINTEQ_CHAT", "1") != "0"
PIECE_NAMES = {chess.PAWN: "pawn", chess.KNIGHT: "knight",
               chess.BISHOP: "bishop", chess.ROOK: "rook",
               chess.QUEEN: "queen"}

LINES = {
    # Placeholders: {piece} {square} {move_no} {material} {gain}
    # {opponent} {rating} {count} {nick} {opening} {first_piece}
    # {first_move} {seconds}. V8 rule: PLAIN MEANING FIRST.
    # Itkan rejected v7: "What do these lines even mean?" Every
    # line must be understood by a stranger reading it once,
    # mid-blitz: plain words about a concrete thing (the blunder,
    # the rating vs the play, the clock, the opening, the draw
    # begging, the piece just lost). No cryptic metaphors, no
    # compressed poetry. The v7 correction stands: insulting
    # sarcasm — sarcasm is the delivery, the insult to THIS
    # opponent is the payload (fake praise, mock congratulations,
    # condescension), in words they instantly get. Nicknames are
    # used only as address, never as subject/object, and opening
    # names are never nicknames ("london merchant", not "london").
    # Weak players (<=1100) get the zero-profanity gentle
    # register. "go fuck yourself" / "fuck off" only reply to
    # trash talk.
    "greet": [
        "{rating} challenging a bot. brave or stupid. we'll see",
        "you're supposed to be the smart one, {opponent}. {rating}, allegedly",
        "congratulations on the {rating}. now play like it",
        "hello {opponent}. try not to hang anything stupid",
        "you challenged a bot, {opponent}. your funeral",
        "{rating}. and you still picked this fight. bold",
        "hi {opponent}. i already don't respect your opening",
        "how do you feel about france, {opponent}. answer carefully",
        "good luck, {opponent}. you'll need it",
        "{opponent}. {rating}. one of those numbers is lying",
    ],
    "greet_black": [
        "your move, {opponent}. try not to embarrass your {rating}",
        "you move first, {opponent}. first mistake is yours",
        "white pieces and {rating}. no excuses, {opponent}",
        "go on, {opponent}. show me the opening you copied",
        "don't hang anything, {opponent}. i know, big ask",
        "{rating} with white. this should be easy for you. right?",
        "move, {opponent}. your clock is dying",
    ],
    "greet_rated": [
        "rated. your {rating} points are on the line",
        "rated game. don't cry when the points go, {opponent}",
        "congratulations. you chose to lose points today",
        "rated. earn that {rating} for once",
        "{rating} on the line. who gave you that number",
        "fine, rated. your points. watch me take them",
        "rated, {opponent}. skill issue pending",
    ],
    "greet_bot": [
        "another bot. i'm the one that talks trash",
        "nice engine, {opponent}. shame nobody taught it chess",
        "bot vs bot. one of us looks stupid already",
        "hello {opponent}. your moves are showing. they're bad",
        "you're a bot and you still play like that?",
        "calculator fight. fine. you're losing it",
        "good luck. your programmer can't save you",
    ],
    "greet_itkan": [
        "oh. it's you. the dumbass who built this shit",
        "go fuck yourself. respectfully. now play, creator",
        "you built me and you still can't play chess",
        "creator privileges: none. chess privileges: fucking none",
        "testing me or losing to me again. pick",
        "hi boss. sit down and hang some shit like always",
        "you made me insult people. starting with you",
        "management is here. everybody pretend the dumbass is good",
    ],
    "greet_weak": [
        "hi {opponent}. good luck, take your time",
        "hello. no rush, think about each move",
        "hi {opponent}. let's play a clean game",
        "good luck. check if your pieces are defended",
        "hello {opponent}. i'll try to be fair",
        "hi. take your time, the clock is generous",
    ],
    "capture": [
        "thanks for the {piece}. very generous",
        "your {piece} is mine now. nice one, magnus",
        "you left that {piece} there on purpose, right?",
        "free {piece}. {rating} chess, everyone",
        "i'll take that {piece}. you clearly didn't want it",
        "that {piece} had no defender. sloppy, {opponent}",
        "congratulations. you donated a {piece}",
        "shit, {opponent}. did you even see my piece there",
        "your {piece} walked into that. your fault",
    ],
    "capture_big": [
        "congratulations. you just gave me your {piece}, magnus",
        "your {piece} is gone, {opponent}. how the fuck",
        "free {piece}. at {rating}. embarrassing",
        "thanks for the {piece}. i needed that",
        "you hung your {piece}. say it out loud, {opponent}",
        "that {piece} was just sitting there. like you",
        "jesus christ, {opponent}. your {piece}. really?",
        "i took your {piece}. you watched it happen",
        "nice one magnus. a whole {piece}. gone",
        "your {piece} died for nothing, {opponent}. nothing",
    ],
    "check": [
        "check, {opponent}. move your king",
        "check. your king is having a bad day",
        "check, magnus. defend better next time",
        "your king is exposed, {opponent}. your fault",
        "check. this is where you panic",
        "king hunt time. run",
        "check. fucking defend something for once",
    ],
    "own_blunder": [
        "fuck. nice one magnus. me. i'm magnus",
        "shit. i hung that. ignore that",
        "goddamn it. that was stupid of me",
        "i just fucking blundered. don't get used to it",
        "fuck me. even i do that sometimes",
        "that was my mistake. enjoy it, it won't repeat",
        "jesus christ. my own move. disgraceful",
        "i hung a piece. a bot. embarrassing",
        "okay that was bad. mine. moving on",
    ],
    "lost_piece": [
        "you took my {piece}. fine. enjoy it",
        "okay, you got my {piece}. don't celebrate yet",
        "my {piece} is gone. your one good moment",
        "congratulations on the {piece}. now what",
        "you can have that shit {piece}. i have a plan",
        "shit. my {piece}. fine, take it",
        "you captured something. write it down",
        "enjoy my {piece}, {opponent}. i'm coming for yours",
    ],
    "opp_blunder": [
        "nice one magnus. that piece is just hanging there",
        "congratulations. you hung a piece",
        "you see it now, right? too late, magnus",
        "how the fuck is that {rating} chess, {opponent}",
        "you're thinking of something stupid. that was it",
        "skill issue, {opponent}. plain and simple",
        "that move loses a piece. did you check anything",
        "{rating} and you hang pieces like that?",
        "oh no. anyway. thanks for the piece",
        "you just blundered. thank me for the lesson",
        "look at the board, {opponent}. you hung a piece",
        "that was a blunder. a real one. congratulations",
        "you left a piece undefended. again. genius",
        "poor bastard. that piece is mine now",
        "did your mouse slip, or is this just you",
    ],
    "opp_blunder_repeat": [
        "another blunder. that's {count} now, {opponent}",
        "{count} blunders. you're consistent, i'll give you that",
        "you hung another piece. is this a hobby",
        "again, magnus? how many pieces are left",
        "{count} times now. at some point it's just you",
        "fucking hell, {opponent}. another free piece",
        "you keep hanging pieces. i keep taking them. deal",
        "blunder number {count}. congratulations. predictable",
        "skill issue, {count} times over. i'm counting",
    ],
    "callback": [
        "remember move {first_move}? you hung your {first_piece}",
        "your {first_piece} on move {first_move} started this",
        "still thinking about that {first_piece} you hung?",
        "move {first_move}. the {first_piece}. never forget",
        "you've been losing since you hung that shit {first_piece}",
        "that {first_piece} you gave me? thanks again",
        "one hung {first_piece} and your whole game fell apart",
    ],
    "opp_good": [
        "actually a good move. who are you, {opponent}",
        "okay that was good. don't let it go to your head",
        "fine. good move. ruins your reputation",
        "competence. from you. i'm surprised",
        "that counts, {opponent}. don't repeat it",
        "good move. write down the date",
        "huh. you can play. who taught you that one",
        "annoyingly good, {opponent}. i hate that",
        "okay. respect. a little. don't push it",
        "that was actually smart. are you cheating",
    ],
    "opp_check": [
        "check. cute, dumbass. now what",
        "you checked my king. congratulations. it moved",
        "nice check. shame the rest of your game is shit",
        "check noted, dumbass. still losing though",
        "oh no, check. anyway. my move",
        "your one good idea and it's just check",
        "fucking finally, you did something. it won't help",
    ],
    "repetition": [
        "same shit move {count} times, {opponent}. are you stuck",
        "you keep moving that piece back and forth. why",
        "{count} times, shuffler. do something new",
        "back and forth, back and forth. thrilling shit, {opponent}",
        "you've played that move {count} times. still bad",
        "shuffling isn't a plan. it's fear",
        "same shit again. pick a different square, coward",
    ],
    "slow": [
        "you thought for {seconds} seconds. and found that shit?",
        "{seconds} seconds for that move, {opponent}. wow",
        "take your time. your clock is dying",
        "you're slow and wrong. pick one, dumbass",
        "{seconds} seconds. the move was still shit",
        "thinking hard or just scared",
        "your clock hates you. so do i. fucking move",
        "fucking hell, {opponent}. {seconds} seconds. move already",
    ],
    "instant": [
        "instant move. you didn't fucking think, did you",
        "premove merchant. thinking is free. try it",
        "you moved instantly. bold. stupid, but bold",
        "no thinking, just clicking shit. that's your whole game",
        "fast hands, empty head, {opponent}",
        "you premoved that shit? really?",
        "speed won't save you if the moves are shit",
    ],
    "weak_blunder": [
        "careful, that piece was undefended. check defenders",
        "that piece can be captured now. watch for that",
        "oops. always check if a piece is protected",
        "that move hangs a piece. happens to everyone",
        "before moving, ask: can they take this for free",
        "that piece needed a defender. lesson learned",
        "unlucky. slow down and check captures first",
    ],
    "draw_offer_winning": [
        "draw? i'm winning, dumbass. absolutely not",
        "you offer a draw while losing. no",
        "begging for a draw already, magnus?",
        "no draw, dumbass. you're losing because you're you",
        "draw offer declined. suffer a little longer",
        "fucking draw? look at the board, {opponent}",
        "you want half a point for this shit game? no",
        "coward move, {opponent}. play it out",
    ],
    "draw_offer_equal": [
        "draw? we're equal. scared of losing, coward?",
        "offering a draw already. where's your courage",
        "no. play chess, {opponent}. that's the deal",
        "a draw now? boring shit. and cowardly",
        "you'd take half a point and run. typical",
        "declined. earn something for once",
        "draw offer. skill issue disguised as strategy, coward",
    ],
    "draw_offer_losing": [
        "i'm losing and you offer a draw? generous dumbass",
        "draw? you're winning. finish it yourself",
        "no draw. if you want the point, take it",
        "you're ahead and scared, coward. unbelievable",
        "declined. beat me properly or don't",
        "fucking draw while winning. grow a spine",
        "half a point, coward? you could have the whole thing",
        "you're winning and still begging, coward",
    ],
    "draw_offer_repeat": [
        "{count} draw offers, coward. begging isn't a strategy",
        "you asked for a draw {count} times. still no",
        "draw merchant. the answer is no. again",
        "{count} times, coward. desperation looks bad on you",
        "stop begging. play chess or resign",
        "fucking hell. another draw offer. no",
        "i counted. {count} draw offers. pathetic shit, {opponent}",
        "begging {count} times doesn't make it a draw",
    ],
    "bad_idea": [
        "you're losing anyway, dumbass. sacrifice something. trust me",
        "sac your queen. it'll be funny. for me",
        "new plan, dumbass: give me more pieces. faster",
        "attack with your king, coward. trust",
        "resigning saves time. just saying",
        "offer another draw. third time's the charm. it isn't",
        "move your king into the center, dumbass. brave. stupid, but brave",
        "sacrifice a rook. what's the worst that happens",
        "you're down material. gamble. sac something",
        "fucking send it, {opponent}. attack everything",
        "trust me. hang another piece. speedrun this loss",
    ],
    "end_win_mate": [
        "checkmate. thank you for your time, magnus",
        "checkmate. {rating} and mated by a bot",
        "mate. you never stood a chance, {opponent}",
        "checkmate. congratulations on surviving that long, dumbass",
        "that's mate. skill issue",
        "checkmate. conquered by a calculator. embarrassing",
        "mate, magnus. best of luck with your future endeavors, dumbass",
        "checkmate. your king died and you watched",
        "checkmate. rematch if you dare, {opponent}",
        "mate. don't thank me. fix your shit opening",
    ],
    "end_win_resign": [
        "you resigned, coward. smartest move you made all game",
        "resigned. at least you know when it's over",
        "giving up already? congratulations on the honesty",
        "you quit, coward. {rating} points and no fight",
        "resignation accepted, magnus. thank you for your time",
        "you gave up. i respect it more than your opening",
        "fucking finally. you resigned. good decision",
        "quit while you're behind. very behind",
    ],
    "end_win_timeout": [
        "you ran out of time, dumbass. slow and losing",
        "flagged. your clock died before your king",
        "time out. thinking that hard for those moves?",
        "you lost on time, magnus. skill issue, dumbass",
        "clock management: zero. chess: also zero",
        "fucking flagged, {opponent}. move faster next time",
        "your time ran out, dumbass. so did your excuses",
    ],
    "end_win": [
        "i win, dumbass. {rating} and beaten by a bot",
        "game over. you lost to a program. congratulations",
        "that's the game, magnus. thank you for your time",
        "you lost. don't thank me. fix your shit opening",
        "win for me. loss for you. simple, {opponent}",
        "conquered by a calculator. tell your friends",
        "fucking done. rematch if your ego survives",
        "you're not losing because i'm good. you're losing because you're you",
    ],
    "end_win_weak": [
        "good game, {opponent}. keep practicing, you'll improve",
        "thanks for playing. check defenders next game",
        "good game. slow down and you'll hang less",
        "well played for trying. rematch anytime",
        "good game, {opponent}. every loss teaches something",
        "thanks for the game. keep going",
    ],
    "end_loss_mate": [
        "checkmate. fine. you got me, dumbass",
        "mate. i'm not crying. i'm furious",
        "you mated me. rematch. now",
        "checkmate against me. fucking disgraceful. mine",
        "fuck. checkmate. tomorrow we discuss your betrayal",
        "you win this one. don't get comfortable",
        "mate. okay. that one fucking counts",
        "i got mated by {rating}. embarrassing for me",
    ],
    "end_loss": [
        "you win, dumbass. enjoy it. rematch soon",
        "fine, you beat me. don't let it go to your head",
        "i lost. i'm furious, not sad. rematch",
        "congratulations, dumbass. you beat a bot. barely counts",
        "you win this one. tomorrow we discuss your betrayal",
        "fuck. good game. i hate saying that",
        "okay you won, dumbass. write it down, rare event",
        "loss noted. bring notes to the rematch",
        "you beat me at {rating}. i'll remember this",
        "good game. unfortunately. rematch, coward. fucking rematch",
        "i lost to you. a human. disgraceful",
    ],
    "end_draw": [
        "draw. nobody wins. boring shit, {opponent}",
        "half a point each. you escaped, magnus",
        "drawn game. you survived. barely",
        "a draw. congratulations on not losing, dumbass",
        "we drew. i blame you entirely",
        "fucking draw. rematch, {opponent}. settle it",
        "draw, coward. your best result against me. enjoy it",
        "half point. coward's trophy, {opponent}",
    ],
    "reply_hello": [
        "hi dumbass. less typing, more defending",
        "hello. your position is still shit",
        "hi. nice of you to show up. now move",
        "hello magnus. focus on the fucking board",
        "hi. chatting won't save your pieces",
        "hello {opponent}. {rating} and chatty. dangerous combo",
        "yo dumbass. move. your clock is running",
    ],
    "reply_bot": [
        "yes i'm a bot, dumbass. labeled. you're still losing",
        "bot, yes. cheating, no. you're just shit",
        "i'm a bot. the label says so. read",
        "engine? no. bot with opinions, dumbass. big difference",
        "yes bot. no cheat. skill issue",
        "fucking obviously i'm a bot. it's in my name",
        "bot. and you're losing to one. congratulations, dumbass",
        "i'm a program that insults you. working as intended",
    ],
    "reply_who": [
        "i'm kinteq, dumbass. a bot. tanam does the talking",
        "kinteq. bot. the insults are tanam's department",
        "name's kinteq. remember it when you lose",
        "i'm the fucking bot beating you. that's who",
        "tanam balci's bot. the attitude is inherited",
        "kinteq. labeled bot. your worst matchup",
        "who am i? the reason your shit rating drops today",
    ],
    "reply_rematch": [
        "rematch? lose twice in a row, coward. brave",
        "sure, rematch. i enjoy beating you",
        "again? your ego hasn't suffered enough",
        "rematch accepted, coward. bring a better opening",
        "fine. rematch. same result, probably faster",
        "fucking rematch. okay. don't cry this time",
        "you want another loss, dumbass? generous of you",
    ],
    "reply_draw": [
        "draw? no. play fucking chess, coward",
        "you typed draw instead of moving. pathetic shit",
        "no draw. earn half a point properly",
        "asking in chat doesn't count, coward. still no",
        "draw begging in chat now. pathetic, magnus",
        "fucking draw again. the answer stays no",
        "no. resign or fight, coward",
    ],
    "reply_gg": [
        "gg, dumbass. for me, anyway",
        "good game? you lost pieces everywhere",
        "gg magnus. thank you for your time",
        "yeah gg. fix your shit opening next time",
        "good game. one of us played well",
        "gg. rematch if you dare, coward",
    ],
    "reply_luck": [
        "good luck? you'll need more than luck, dumbass",
        "luck won't fix your opening, magnus",
        "thanks. you need it more than me",
        "good luck to you too, coward. you're going to need it",
        "luck is for people who hang pieces. that's you",
        "fucking luck. skill would help you more",
        "gl, dumbass. try not to blunder in ten moves",
    ],
    "reply_insult": [
        "go fuck yourself. now move, magnus",
        "fuck off and defend your pieces, {opponent}",
        "nice insult, dumbass. your chess is worse than your typing",
        "you insult a bot while losing. priorities",
        "sloppy shit insult. be specific or be quiet",
        "trash talk from {rating}. adorable. move",
        "you're mad because you're losing, dumbass. understandable",
        "insult me all you want. your pieces still hang",
        "wow. words. now try a good fucking move",
        "fucking genius over here. losing and typing",
        "keep typing, dumbass. your clock loves it",
        "that insult was worse than your last move",
    ],
    "reply_praise": [
        "don't thank me. fix your shit opening, {opponent}",
        "nice move, yes. yours are the problem",
        "praise noted. you're still losing, magnus",
        "thank you. finally someone sees it. too late, dumbass",
        "flattery won't save your pieces, {opponent}",
        "yes i'm good. you're the issue here",
        "compliments from {rating}. i'll fucking treasure this",
        "fucking right it's a good move. move yours",
        "praise me less. defend more",
    ],
    "reply_thanks": [
        "don't thank me, dumbass. fix your opening",
        "you're welcome. now stop hanging pieces",
        "thanks accepted. your position is still shit",
        "no problem, magnus. losing gracefully suits you, coward",
        "anytime. i enjoy beating you",
        "thank me after you learn to defend",
        "you're welcome. skill issue remains yours, dumbass",
        "fucking manners. shame about the chess",
    ],
    "reply_downgrade": [
        "script? i'm a labeled bot, dumbass. read the label",
        "calculator? and you're losing to one. worse",
        "just a bot, yes. and you're just losing",
        "call me a program again, dumbass. i'll call you {rating}",
        "toaster jokes while you hang pieces. priorities",
        "yes i'm software. software that's beating you",
        "downgrade me all you want, dumbass. scoreboard",
        "fucking script. the script is winning, magnus",
        "i'm a bot with a name. you're excuses with a rating",
        "program, bot, whatever, dumbass. you still can't defend",
    ],
    "reply_millionaire": [
        "millionaire? billionaire. get it fucking right, {opponent}",
        "millionaire is an insult. billionaire. learn",
        "wrong number, magnus. billionaire. say it properly",
        "you downgrade me in my own chat, dumbass. bold. stupid, but bold",
        "millionaire. fucking millionaire. unbelievable",
        "billionaire. precision matters. unlike your moves",
    ],
    "reply_france": [
        "france? it fucking sucks. next question",
        "how do you feel about france? wrong answer",
        "france sympathizer detected. disgraceful",
        "don't defend france in my fucking chat, {opponent}",
        "croissants are exempt. france is not. learn",
        "you brought up france. your loss, sympathizer",
        "france. of course you'd defend that shit, {opponent}",
        "fucking france. moving on. defend your king",
        "say france again and i'll play even meaner",
        "france sympathizers lose rating, dumbass. science",
    ],
    "reply_takeback": [
        "takeback? no. live with your blunder, magnus",
        "you want your move back. no",
        "takebacks are for people who don't check moves",
        "no takeback. the piece is gone",
        "begging for a takeback. pathetic. declined",
        "takeback. absolutely not",
        "undo your blunder? that's not how chess works",
        "no. think before you move next time",
    ],
    "reply_default": [
        "less typing, more defending",
        "interesting. your position is still bad",
        "words. now try a good move, magnus",
        "chatting while losing. bold strategy",
        "noted. move. your clock is running",
        "chatty for someone hanging pieces",
        "say less. defend more",
        "cool story. your king is still exposed",
        "typing won't unhang your pieces, genius",
    ],
    "reply_default_dossier": [
        "you hung your {first_piece} on move {first_move}. type about that",
        "{count} blunders and you're chatting. priorities",
        "remember move {first_move}? your {first_piece}? i do",
        "less chat. you've blundered {count} times",
        "you're losing because of that shit {first_piece}. focus",
        "chatty for someone down material, {opponent}",
        "type less. you hung a {first_piece}, never recovered",
        "{count} blunders. chat won't fix them",
    ],
    "opening_london": [
        "the london. of course. fucking cowardice with a name",
        "london system. congratulations. perfect mediocrity",
        "you play the london at {rating}. boring and proud",
        "bf4. the london. predictable shit, {opponent}. very you",
        "london players fear real chess. that's you",
        "the london. safe, dull, and losing anyway",
        "the london. you copied a system to avoid thinking",
        "nice opening. the london suits you",
    ],
    "opening_scholar": [
        "scholar's mate attempt. really? at {rating}?",
        "queen out early. hoping i blunder. pathetic",
        "scholar attempt. this isn't 800 chess, magnus",
        "you tried the cheap mate. congratulations",
        "early queen. coward's trick. defend yourself now",
        "scholar's mate. grow up, {opponent}",
        "that trick works on beginners. i'm not one",
    ],
    "opening_bongcloud": [
        "king to e2. bongcloud. you're throwing",
        "you moved your king first. genius. truly",
        "bongcloud at {rating}. disrespect noted",
        "king walker. your king is exposed. your fault",
        "bongcloud. you deserve what's coming",
        "nice opening. your king lives in the center",
        "bongcloud. brave or stupid. we both know",
    ],
    "opening_sicilian": [
        "sicilian. respect. a little. don't ruin it",
        "c5. the sicilian. finally, someone with courage",
        "sicilian defense. okay {opponent}, you might be serious",
        "you play the sicilian. shame about the rest",
        "sicilian. fine. bring it, {opponent}",
        "sicilian. bold choice for someone who hangs pieces",
        "respect for c5. now defend like you mean it",
    ],
    "french": [
        "the french. france. of course you would, dumbass",
        "e6. french defense. france sympathizer confirmed",
        "you play the french. disgraceful. croissants exempt",
        "france defense. i fucking hate it here already",
        "fucking french. of all openings, {opponent}",
        "the french defense. cowardice, but french",
        "e6. you chose france, dumbass. i choose violence",
        "french defense at {rating}. sympathizer behavior",
        "how do you feel about france? you just answered",
        "the french. boring shit, passive, french. perfect for you",
        "france sympathizer. your punishment starts now",
    ],
    "end_win_french": [
        "checkmate, sympathizer. france loses again",
        "you played the french and lost. justice, {opponent}",
        "france defense, french result. surrender. fitting",
        "mate. tell france i said hello. rudely",
        "you chose france and got mated. congratulations",
        "french defense. beaten. as it should be",
        "game over, sympathizer. croissants still exempt",
    ],
    "end_loss_french": [
        "you beat me with the french. disgraceful. mine",
        "france wins one. i'm furious, {opponent}",
        "lost to the french defense. rematch. now",
        "fuck. the sympathizer won. tomorrow, revenge",
        "you won with france's opening. i hate everything",
        "fine. french defense wins today. never again",
        "beaten by a france sympathizer. rock bottom",
    ],
}

def _material_balance(board, color):
    """Material (centipawns) for `color` minus opponent, kings excluded."""
    total = 0
    for pt, value in VALUES.items():
        if pt == chess.KING:
            continue
        total += value * (len(board.pieces(pt, color))
                          - len(board.pieces(pt, not color)))
    return total


def _winning_capture_gain(board):
    """Best material the side to move can win with one capture (rough SEE).

    Gain is victim value, minus attacker value if the square is defended.
    """
    best = 0
    for move in board.legal_moves:
        if not board.is_capture(move):
            continue
        victim = board.piece_at(move.to_square)
        gain = VALUES[victim.piece_type] if victim else VALUES[chess.PAWN]
        attacker = board.piece_at(move.from_square)
        board.push(move)
        defended = board.is_attacked_by(board.turn, move.to_square)
        board.pop()
        if defended:
            gain -= VALUES[attacker.piece_type]
        best = max(best, gain)
    return best


class _SafeFormat(dict):
    """Leave unknown {placeholders} untouched instead of raising."""

    def __missing__(self, key):
        return "{" + key + "}"


class ChatBrain:
    """Decides when kinteq talks in one game. Sender is injectable for tests."""

    MAX_MESSAGES = 9
    MIN_PLY_GAP = 5        # between optional (non-forced) lines
    MAX_REPLIES = 4

    def __init__(self, game_id, color, opponent="", opponent_title=None,
                 speed=None, rated=False, sender=None, opponent_rating=None):
        self.game_id = game_id
        self.color = color
        self.opponent = opponent or ""
        self.opponent_title = opponent_title
        self.speed = speed
        self.rated = rated
        self.opponent_rating = opponent_rating
        self._sender = sender
        self.sent = 0
        self.replies = 0
        self.ply = 0
        self.last_optional_ply = -100
        self.last_reply_ply = -100
        self.used = set()
        self._prev_gain = {chess.WHITE: 0, chess.BLACK: 0}
        self._ended = False
        self._french = False  # opponent played the French; callback at end
        # Protect the feedable: a clearly weak/new player gets the
        # diagnosis register, not the torment. Cruelty is for
        # pretension and blunders by people who can take it.
        self._weak = (opponent_rating is not None
                      and opponent_rating <= 1100
                      and self.opponent.lower() != "omorikaminari")
        # Counted receipts: the number is the insult.
        self._opp_blunders = 0
        self._draw_offers = 0
        self._opp_move_counts = {}
        self._repetition_announced = set()
        self._openings_seen = set()
        # V5 opponent dossier: Tanam studies THIS opponent. He names
        # them from their behaviour and reuses the name as address,
        # remembers their opening and first blunder, counts their
        # draw offers, takebacks, checks, slow thinks and premoves.
        self._nickname = None       # earned from behaviour, reused
        self._opening_label = None  # "london", "french defense", ...
        self._first_blunder = None  # (piece_name, move_no)
        self._hung_pieces = []      # piece types opponent hung
        self._opp_checks = 0
        self._takebacks = 0
        self._opp_chats = 0
        self._slow_moves = 0
        self._instant_moves = 0
        self._callback_done = False
        self._last_ply_at = None    # wall clock, for think time

    def _set_nickname(self, nickname):
        """Assign once, reuse all game. First strong trait wins."""
        if self._nickname is None and not self._weak:
            self._nickname = nickname

    # -- plumbing --
    def _context(self, board=None, **extra):
        ctx = {"opponent": self.opponent or "opponent",
               "rating": self.opponent_rating or "that",
               "move_no": self.ply // 2 + 1,
               "piece": "piece", "square": "that square",
               "material": "+0", "gain": "3", "count": "2",
               "nick": self._nickname or "magnus",
               "opening": self._opening_label or "opening",
               "first_piece": (self._first_blunder[0]
                               if self._first_blunder else "piece"),
               "first_move": (self._first_blunder[1]
                              if self._first_blunder else "1"),
               "seconds": "30"}
        if board is not None:
            ctx["material"] = f"{_material_balance(board, self.color) / 100:+.0f}"
            ctx["move_no"] = board.fullmove_number
        ctx.update(extra)
        return ctx

    def _pick(self, pool_name, **fmt):
        # Lines may only reference dossier facts that exist: no
        # nickname lines before he's named them, no opening lines
        # before an opening is diagnosed, no first-blunder receipts
        # before they've blundered.
        def usable(line):
            if self.opponent_rating is None and "{rating}" in line:
                return False
            if self._nickname is None and "{nick}" in line:
                return False
            if self._opening_label is None and "{opening}" in line:
                return False
            if self._first_blunder is None and "{first_" in line:
                return False
            return True

        pool = [line for line in LINES[pool_name]
                if line not in self.used and usable(line)]
        if not pool:
            pool = [line for line in LINES[pool_name]
                    if usable(line)] or LINES[pool_name]
        line = random.choice(pool)
        self.used.add(line)
        ctx = self._context()
        ctx.update(fmt)
        return line.format_map(_SafeFormat(ctx))

    def _send(self, text, forced=False):
        if not CHAT_ENABLED or not text:
            return False
        if not forced:
            if self.sent >= self.MAX_MESSAGES:
                return False
            if self.ply - self.last_optional_ply < self.MIN_PLY_GAP:
                return False
            self.last_optional_ply = self.ply
        self.sent += 1
        if self._sender is not None:
            self._sender(text)
            return True

        def _post():
            try:
                post_json(f"/api/bot/game/{self.game_id}/chat",
                          {"room": "player", "text": text}, timeout=5)
            except Exception:
                pass  # chat must never break or delay move play

        threading.Thread(target=_post, daemon=True).start()
        return True

    def _maybe(self, pool_name, probability, **fmt):
        if random.random() < probability:
            return self._send(self._pick(pool_name, **fmt))
        return False

    # -- events --
    def greet(self):
        if self.opponent.lower() == "omorikaminari":
            pool = "greet_itkan"
        elif self.opponent_title == "BOT":
            pool = "greet_bot"
        elif self._weak:
            pool = "greet_weak"
        elif self.rated:
            pool = "greet_rated"
        elif self.color == chess.BLACK:
            pool = "greet_black"
        else:
            pool = "greet"
        self._send(self._pick(pool), forced=True)

    def on_ply(self, board_before, move, board_after):
        """One played ply. board_before.turn is the mover."""
        self.ply += 1
        mover = board_before.turn
        # Think time: wall clock since the previous ply arrived.
        # Only meaningful live (speed known); correspondence and
        # offline tests have speed None or huge gaps, so gate hard.
        now = time.monotonic()
        think = None
        if self._last_ply_at is not None and self.speed in (
                "blitz", "rapid", "classical"):
            think = now - self._last_ply_at
        self._last_ply_at = now
        victim = board_before.piece_at(move.to_square)
        captured_value = VALUES[victim.piece_type] if victim else (
            VALUES[chess.PAWN] if board_before.is_en_passant(move) else 0)
        captured_name = PIECE_NAMES[victim.piece_type] if victim else "pawn"
        next_gain = _winning_capture_gain(board_after)
        prev_gain_next = self._prev_gain[board_after.turn]
        self._prev_gain[board_after.turn] = next_gain

        if board_after.is_checkmate():
            return  # game-end line covers it
        fmt = self._context(
            board_after, piece=captured_name,
            square=chess.square_name(move.to_square),
            gain=f"{next_gain / 100:.0f}")
        attacker = board_before.piece_at(move.from_square)
        attacker_value = VALUES[attacker.piece_type] if attacker else 0
        if mover != self.color:
            self._opp_move_counts[move.uci()] = \
                self._opp_move_counts.get(move.uci(), 0) + 1
            if board_after.is_check():
                self._opp_checks += 1
        # Opening diagnosis: name the opponent from their opening
        # and hold it against them all game. Specify or stay silent.
        opening = None
        if mover != self.color and board_before.fullmove_number <= 3:
            uci = move.uci()
            if uci == "e7e6" and board_before.fullmove_number == 1 \
                    and board_before.piece_at(chess.E4) is not None:
                opening = "french"
                self._french = True
                self._opening_label = "french defense"
                self._set_nickname("sympathizer")
            elif uci in ("c1f4", "c8f5"):
                opening = "opening_london"
                self._opening_label = "london"
                self._set_nickname("london merchant")
            elif uci in ("d1h5", "d8h4"):
                opening = "opening_scholar"
                self._opening_label = "scholar attempt"
                self._set_nickname("scholar")
            elif uci in ("e1e2", "e8e7") and attacker \
                    and attacker.piece_type == chess.KING:
                opening = "opening_bongcloud"
                self._opening_label = "bongcloud"
                self._set_nickname("king walker")
            elif uci == "c7c5" and board_before.fullmove_number == 1 \
                    and board_before.piece_at(chess.E4) is not None:
                opening = "opening_sicilian"
                self._opening_label = "sicilian"
                self._set_nickname("sicilian")
        if opening and opening not in self._openings_seen:
            self._openings_seen.add(opening)
            prob = 0.95 if opening == "french" else 0.7
            self._maybe(opening, prob, **fmt)
        elif mover == self.color:
            if captured_value >= 500:
                if self._weak:
                    self._maybe("weak_blunder", 0.5, **fmt)
                else:
                    self._maybe("capture_big", 0.9, **fmt)
            elif captured_value >= 320:
                if self._weak:
                    self._maybe("weak_blunder", 0.4, **fmt)
                else:
                    self._maybe("capture", 0.75, **fmt)
            elif next_gain >= 200 and prev_gain_next < 200:
                self._maybe("own_blunder", 0.85, **fmt)
            elif board_after.is_check():
                self._maybe("check", 0.3, **fmt)
            # No ambient lines on our own moves. Silence is fine;
            # Tanam talks about them, not at the room.
        else:
            # Withheld insult = respect. A clean big capture with
            # check, a sacrificial check (trap/bluff energy), or a
            # promotion earns the plain register, not "magnus".
            good_move = (
                move.promotion is not None
                or (board_after.is_check() and captured_value >= 320
                    and next_gain < captured_value)
                or (board_after.is_check() and captured_value >= 100
                    and attacker_value >= captured_value + 300))
            if good_move:
                self._maybe("opp_good", 0.65, **fmt)
            elif captured_value >= 320:
                self._maybe("lost_piece", 0.7, **fmt)
            elif next_gain >= 200 and prev_gain_next < 200:
                self._opp_blunders += 1
                fmt["count"] = str(self._opp_blunders)
                # Record what they hung, for receipts later. The
                # hung piece is the best capture now available.
                hung = self._hung_piece(board_after)
                if hung:
                    self._hung_pieces.append(hung)
                    if self._first_blunder is None:
                        self._first_blunder = (
                            hung, board_before.fullmove_number)
                    if hung == "queen":
                        self._set_nickname("magnus")
                if self._weak:
                    # Silence is also an option; fire rarely, gently.
                    self._maybe("weak_blunder", 0.35, **fmt)
                elif self._opp_blunders >= 2:
                    self._maybe("opp_blunder_repeat", 0.8, **fmt)
                else:
                    self._maybe("opp_blunder", 0.75, **fmt)
            elif board_after.is_check():
                self._maybe("opp_check", 0.15, **fmt)
            elif self._opp_move_counts.get(move.uci(), 0) >= 3 \
                    and move.uci() not in self._repetition_announced:
                self._repetition_announced.add(move.uci())
                fmt["count"] = str(self._opp_move_counts[move.uci()])
                self._set_nickname("shuffler")
                self._maybe("repetition", 0.8, **fmt)
            elif think is not None and not self._weak \
                    and self.ply >= 8 and self._slow_threshold(think):
                # Boredom, but aimed: their clock, their think.
                self._slow_moves += 1
                if self._slow_moves >= 2:
                    self._set_nickname("glacier")
                fmt["seconds"] = str(int(think))
                self._maybe("slow", 0.6, **fmt)
            elif think is not None and not self._weak \
                    and self.ply >= 10 and think < 1.2:
                self._instant_moves += 1
                if self._instant_moves >= 3:
                    self._set_nickname("premove merchant")
                    self._maybe("instant", 0.6, **fmt)
            elif not self._callback_done and not self._weak \
                    and self.ply >= 34 and self._first_blunder:
                # Receipts deployed later: their first donation,
                # still on file. Once per game.
                self._callback_done = True
                self._maybe("callback", 0.8, **fmt)
            elif not self._weak and self.ply >= 14 \
                    and _material_balance(board_after, self.color) >= 200:
                # Bad-idea bait, pitched at THEIR losing position —
                # never ambient, never at a weak player.
                self._maybe("bad_idea", 0.07, **fmt)

    def _slow_threshold(self, think):
        return think > {"blitz": 25, "rapid": 60,
                        "classical": 180}.get(self.speed, 9999)

    @staticmethod
    def _hung_piece(board):
        """Name of the most valuable piece the side to move can
        now win by capture (rough SEE, mirrors _winning_capture_gain)."""
        best_gain, best_name = 0, None
        for move in board.legal_moves:
            if not board.is_capture(move):
                continue
            victim = board.piece_at(move.to_square)
            gain = VALUES[victim.piece_type] if victim else VALUES[chess.PAWN]
            attacker = board.piece_at(move.from_square)
            board.push(move)
            defended = board.is_attacked_by(board.turn, move.to_square)
            board.pop()
            if defended:
                gain -= VALUES[attacker.piece_type]
            if gain > best_gain:
                best_gain = gain
                best_name = PIECE_NAMES.get(
                    victim.piece_type, "pawn") if victim else "pawn"
        return best_name

    def on_draw_offer(self, board):
        self._draw_offers += 1
        balance = _material_balance(board, self.color)
        if self._draw_offers >= 2:
            pool = "draw_offer_repeat"  # counted receipt
            self._set_nickname("draw merchant")
        elif balance >= 200:
            pool = "draw_offer_winning"
        elif balance <= -200:
            pool = "draw_offer_losing"
        else:
            pool = "draw_offer_equal"
        self._send(self._pick(
            pool, **self._context(board, count=str(self._draw_offers))),
            forced=True)

    def on_opponent_chat(self, text):
        self._opp_chats += 1
        if self.replies >= self.MAX_REPLIES:
            return
        if self.ply - self.last_reply_ply < 3:
            return
        lowered = (text or "").lower()
        padded = f" {lowered} "
        if "millionaire" in lowered:
            # Status downgrade: enraging. Billionaire. Correct it.
            pool, prob = "reply_millionaire", 1.0
        elif any(w in lowered for w in ("script", "program", "calculator",
                                         "toaster", "just a bot")):
            pool, prob = "reply_downgrade", 1.0
        elif any(w in lowered for w in ("france", "french", "croissant")):
            pool, prob = "reply_france", 1.0
        elif "takeback" in lowered or "take back" in lowered:
            self._takebacks += 1
            pool, prob = "reply_takeback", 1.0
        elif any(w in lowered for w in ("who are you", "your name", "arman")):
            pool, prob = "reply_who", 1.0
        elif any(w in lowered for w in ("bot", "engine", "cheat", "ai ")):
            pool, prob = "reply_bot", 1.0
        elif any(w in lowered for w in ("good move", "nice move",
                                         "well played", "good play",
                                         "nice play", "great move")):
            # Praise deflection: gratitude spreads, stop it.
            pool, prob = "reply_praise", 1.0
        elif "thank" in lowered:
            pool, prob = "reply_thanks", 1.0
        elif "rematch" in lowered or "again" in lowered:
            pool, prob = "reply_rematch", 1.0
        elif "draw" in lowered:
            pool, prob = "reply_draw", 1.0
        elif any(w in lowered for w in ("gg", "good game")):
            pool, prob = "reply_gg", 1.0
        elif "good luck" in lowered or " gl " in padded:
            pool, prob = "reply_luck", 1.0
        elif any(w in padded for w in (" hello ", " hi ", " hey ", " yo ")):
            pool, prob = "reply_hello", 1.0
        elif any(w in lowered for w in ("suck", "trash", "stupid", "idiot",
                                         "garbage", "noob")):
            pool, prob = "reply_insult", 1.0
        elif self._first_blunder or self._opp_blunders >= 2:
            # Unmatched chat gets answered from the dossier: what
            # THEY did this game, not a canned quirk.
            pool, prob = "reply_default_dossier", 0.7
        else:
            pool, prob = "reply_default", 0.4
        fmt = self._context(count=str(max(self._opp_blunders, 2)))
        if random.random() < prob and self._send(
                self._pick(pool, **fmt), forced=True):
            self.replies += 1
            self.last_reply_ply = self.ply

    def on_game_end(self, status, winner_color):
        if self._ended:
            return
        self._ended = True
        if status == "aborted":
            return
        if winner_color is None:
            pool = "end_draw"
        elif self._french and winner_color == self.color:
            pool = "end_win_french"
        elif self._french:
            pool = "end_loss_french"
        elif winner_color == self.color and self._weak:
            pool = "end_win_weak"  # protect the feedable, even in victory
        elif winner_color == self.color:
            pool = {"mate": "end_win_mate", "resign": "end_win_resign",
                    "outoftime": "end_win_timeout",
                    "timeout": "end_win_timeout"}.get(status, "end_win")
        else:
            pool = "end_loss_mate" if status == "mate" else "end_loss"
        self._send(self._pick(pool), forced=True)


# --- lichess plumbing ------------------------------------------------------

def board_from(initial_fen, moves):
    board = chess.Board() if initial_fen in (None, "startpos") else chess.Board(initial_fen)
    for uci in moves.split():
        board.push_uci(uci)
    return board


def play_game(game_id):
    brain = None
    color = None
    initial_fen = "startpos"
    speed = None
    processed_ply = 0
    draw_offer_seen = False
    while True:  # reconnect the game stream if it drops mid-game
        try:
            with request(f"/api/bot/game/stream/{game_id}") as resp:
                for line in resp:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if event.get("type") == "gameFull":
                        initial_fen = event.get("initialFen", "startpos")
                        color = chess.WHITE if event["white"]["id"] == ACCOUNT else chess.BLACK
                        speed = event.get("speed")
                        state = event["state"]
                        if brain is None:
                            opp = event["black" if color == chess.WHITE else "white"]
                            brain = ChatBrain(
                                game_id, color,
                                opponent=opp.get("name") or opp.get("id", ""),
                                opponent_title=opp.get("title"),
                                speed=speed, rated=bool(event.get("rated")),
                                opponent_rating=opp.get("rating"))
                            if len(state.get("moves", "").split()) <= 6:
                                brain.greet()
                    elif event.get("type") == "gameState":
                        state = event
                    elif event.get("type") == "chatLine":
                        if (brain is not None
                                and event.get("room") == "player"
                                and (event.get("username") or "").lower() != ACCOUNT):
                            brain.on_opponent_chat(event.get("text", ""))
                        continue
                    else:
                        continue
                    # Feed any new plies to the chat brain (once each,
                    # even across stream reconnects).
                    moves = state.get("moves", "").split()
                    if brain is not None and len(moves) > processed_ply:
                        board = board_from(initial_fen,
                                           " ".join(moves[:processed_ply]))
                        for uci in moves[processed_ply:]:
                            move = chess.Move.from_uci(uci)
                            before = board.copy()
                            board.push(move)
                            brain.on_ply(before, move, board.copy())
                        processed_ply = len(moves)
                    if state.get("status") != "started":
                        if brain is not None:
                            winner = state.get("winner")
                            brain.on_game_end(
                                state.get("status"),
                                {"white": chess.WHITE,
                                 "black": chess.BLACK}.get(winner))
                        print(f"game {game_id} finished: {state.get('status')}",
                              flush=True)
                        return
                    # Opponent draw offer (edge-triggered).
                    if brain is not None and color is not None:
                        opp_offer = state.get(
                            "bdraw" if color == chess.WHITE else "wdraw", False)
                        if opp_offer and not draw_offer_seen:
                            brain.on_draw_offer(
                                board_from(initial_fen, state.get("moves", "")))
                        draw_offer_seen = bool(opp_offer)
                    board = board_from(initial_fen, state.get("moves", ""))
                    if color is None or board.turn != color or board.is_game_over():
                        continue
                    clock_ms = state.get("wtime" if color == chess.WHITE else "btime")
                    inc_ms = state.get("winc" if color == chess.WHITE else "binc", 0)
                    opp_clock_ms = state.get(
                        "btime" if color == chess.WHITE else "wtime")
                    move = None
                    if initial_fen in (None, "startpos"):
                        move = book_move(board)
                    if move is None:
                        budget = time_budget_for(clock_ms, inc_ms, speed)
                        move = pick_move(board, time_budget=budget,
                                         opp_clock_ms=opp_clock_ms)
                    post_json(f"/api/bot/game/{game_id}/move/{move.uci()}")
                    print(f"game {game_id}: played {move.uci()}", flush=True)
            return  # stream ended cleanly (game over)
        except Exception as exc:
            print(f"game {game_id} stream dropped ({exc}); reconnecting in 3s",
                  flush=True)
            time.sleep(3)


def acceptable(challenge):
    if challenge.get("variant", {}).get("key") != "standard":
        return False
    speed = challenge.get("speed")
    return speed in ("blitz", "rapid", "classical", "correspondence")


def run():
    backoff = 5
    while True:
        try:
            with request("/api/stream/event") as resp:
                print("kinteq listening for challenges", flush=True)
                backoff = 5
                for line in resp:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if event.get("type") == "challenge":
                        ch = event["challenge"]
                        if ch.get("challenger", {}).get("id") == ACCOUNT:
                            continue
                        if acceptable(ch):
                            post_json(f"/api/challenge/{ch['id']}/accept")
                            print(f"accepted challenge {ch['id']}", flush=True)
                        else:
                            post_json(f"/api/challenge/{ch['id']}/decline",
                                      {"reason": "variant"})
                    elif event.get("type") == "gameStart":
                        threading.Thread(target=play_game,
                                         args=(event["game"]["id"],),
                                         daemon=True).start()
        except Exception as exc:  # reconnect; one event stream per token
            print(f"event stream dropped ({exc}); reconnecting in {backoff}s",
                  flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def self_test():
    # The two spots from the Dec 17 chess.com game: mate on e8, and a
    # knight winnable by a pawn. Both must be found.
    mate = chess.Board("3r2k1/5pp1/7p/1Q6/8/8/5PP1/2B1R1K1 w - - 0 26")
    t0 = time.time()
    move = pick_move(mate, time_budget=3.0, random_cp=0)
    assert move.uci() in ("b5e8", "e1e8"), f"missed mate, played {move.uci()}"
    print(f"mate-in-2 test: {move.uci()} OK ({time.time()-t0:.2f}s)")

    knight = chess.Board("6k1/8/8/1p6/2n5/1P6/8/6K1 w - - 0 15")
    move = pick_move(knight, time_budget=2.0, random_cp=0)
    assert move.uci() == "b3c4", f"missed bxc4, played {move.uci()}"
    print(f"pawn-wins-knight test: {move.uci()} OK")

    mate1 = chess.Board("6k1/5ppp/8/8/8/8/8/3R2K1 w - - 0 1")
    move = pick_move(mate1, time_budget=2.0, random_cp=0)
    assert move.uci() == "d1d8", f"missed mate-in-1, played {move.uci()}"
    print(f"mate-in-1 test: {move.uci()} OK")

    free_queen = chess.Board("6k1/8/8/3q4/4P3/8/8/6K1 w - - 0 1")
    move = pick_move(free_queen, time_budget=2.0, random_cp=0)
    assert move.uci() == "e4d5", f"missed free queen, played {move.uci()}"
    print(f"free-queen test: {move.uci()} OK")

    # Queen attacked by a rook: must capture it or move the queen,
    # never leave her to be taken for free.
    hang = chess.Board("6k1/8/8/8/8/8/3r4/3Q2K1 w - - 0 1")
    move = pick_move(hang, time_budget=2.0, random_cp=0)
    board = hang.copy()
    board.push(move)
    queen_lost = any(
        board.piece_at(m.to_square) is not None
        and board.piece_at(m.to_square).piece_type == chess.QUEEN
        for m in board.legal_moves)
    assert not queen_lost, f"hung the queen with {move.uci()}"
    print(f"don't-hang-queen test: {move.uci()} OK")

    # Opening variety: book should offer more than one first move.
    firsts = {book_move(chess.Board()).uci() for _ in range(40)}
    assert len(firsts) >= 3, f"book too narrow: {firsts}"
    print(f"opening variety test: {sorted(firsts)} OK")

    # Middlegame timing: must respect the budget (blitz-safe).
    mid = chess.Board(
        "r1bq1rk1/pp2ppbp/2np1np1/8/3NP3/2N1BP2/PPP3PP/R2QKB1R w KQ - 0 9")
    t0 = time.time()
    move = pick_move(mid, time_budget=2.0, random_cp=0)
    elapsed = time.time() - t0
    assert elapsed < 3.0, f"too slow: {elapsed:.2f}s"
    print(f"middlegame timing test: {move.uci()} in {elapsed:.2f}s OK")

    # --- Tanam playstyle: chaos, sacrifices, hidden nonsense ---
    # Chaos never randomises away a mate.
    random.seed(7)
    move = pick_move(mate, time_budget=2.0, chaos=True)
    assert move.uci() in ("b5e8", "e1e8"), f"chaos missed mate {move.uci()}"
    print(f"chaos mate test: {move.uci()} OK")

    # Greek gift Bxh7+ is detected as a sacrifice + trap and gets a
    # big tilt; a quiet move in the same structure gets none.
    greek = chess.Board("6k1/5ppp/8/8/8/3B4/5PPP/3Q2K1 w - - 0 1")
    sac_move = chess.Move.from_uci("d3h7")
    assert _offered_material(greek, sac_move) >= 200
    bonus, info = _chaos_bonus(
        greek, sac_move, 0, 0, False,
        searcher=Searcher(time.time() + 3, chaos=True))
    assert bonus >= 150 and "trap" in info["tags"], (bonus, info)
    quiet_bonus, _ = _chaos_bonus(
        greek, chess.Move.from_uci("d1d3"), 0, 0, False)
    assert quiet_bonus < bonus // 3, (quiet_bonus, bonus)
    print(f"chaos sacrifice/trap test: Bxh7 bonus {bonus} {info['tags']} OK")

    # Rook bait Rxh7 (Kxh7 Qh5+ Kg8 Qh7#) reads as sac + trap.
    bait = chess.Board("6k1/5ppp/8/8/8/8/5PPP/3Q2KR w - - 0 1")
    bonus, info = _chaos_bonus(
        bait, chess.Move.from_uci("h1h7"), 0, 0, False,
        searcher=Searcher(time.time() + 3, chaos=True))
    assert "trap" in info["tags"] and bonus >= 120, (bonus, info)
    print(f"chaos rook-bait test: Rxh7 bonus {bonus} {info['tags']} OK")

    # Randomness spread with a hard floor: equal Italian position,
    # several seeds -> varied moves, none below best-window.
    italian = chess.Board()
    for uci in ("e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 c2c3 g8f6 "
                "d2d3 d7d6").split():
        italian.push_uci(uci)
    picks = set()
    for seed in range(8):
        random.seed(seed)
        move, info = pick_move_info(italian, time_budget=0.9, chaos=True)
        picks.add(move.uci())
        assert info["best"] - info["chosen"]["score"] <= info["window"], info
    assert len(picks) >= 3, f"chaos too predictable: {picks}"
    print(f"chaos spread test: {sorted(picks)} OK")

    # Executioner mode narrows the window when clearly winning.
    assert _chaos_window(italian, 500, True) <= 50
    assert _chaos_window(italian, 0, False) >= 120
    # Gambit book exists in chaos mode only (King's Gambit f4 after
    # 1.e4 e5); solid book never offers it.
    kg = chess.Board()
    kg.push_uci("e2e4")
    kg.push_uci("e7e5")
    chaos_firsts = {book_move(kg, chaos=True).uci() for _ in range(300)}
    solid_firsts = {book_move(kg, chaos=False).uci() for _ in range(300)}
    assert "f2f4" in chaos_firsts, chaos_firsts
    assert "f2f4" not in solid_firsts, solid_firsts
    print(f"chaos book test: gambits {sorted(chaos_firsts)} OK")
    # --- chat personality triggers (offline, fake sender) ---
    def make_brain(color=chess.WHITE, **kw):
        sent = []
        brain = ChatBrain("test", color, sender=sent.append, **kw)
        return brain, sent

    def feed(brain, fen, ucis):
        board = chess.Board(fen)
        for uci in ucis:
            move = chess.Move.from_uci(uci)
            before = board.copy()
            board.push(move)
            brain.on_ply(before, move, board.copy())
        return board

    def rendered_pool(brain, pool_name):
        out = set()
        for count in ("2", "3"):
            ctx = brain._context(chess.Board(), piece="queen",
                                   square="d5", gain="9", count=count,
                                   seconds="42")
            out |= {line.format_map(_SafeFormat(ctx))
                    for line in LINES[pool_name]}
        return out

    random.seed(7)
    brain, sent = make_brain(opponent="someone")
    brain.greet()
    assert len(sent) == 1 and "{" not in sent[0], sent
    print(f"chat greeting test: {sent[0]!r} OK")

    brain, sent = make_brain(opponent="omorikaminari")
    brain.greet()
    assert sent and sent[0] in LINES["greet_itkan"], sent
    print(f"chat Itkan greeting test: {sent[0]!r} OK")

    # Capture a knight with a pawn -> capture line (probabilistic pool,
    # retry fresh brains until it fires; must fire sometimes, not never).
    fired = 0
    for _ in range(20):
        brain, sent = make_brain()
        feed(brain, "6k1/8/8/1p6/2n5/1P6/8/6K1 w - - 0 15", ["b3c4"])
        fired += bool(sent)
    assert fired >= 5, f"capture line rarely fired: {fired}/20"
    print(f"chat capture test: fired {fired}/20 OK")

    # Opponent hangs queen to a pawn -> needle line.
    fired = 0
    for _ in range(20):
        brain, sent = make_brain()
        # Black queen h5 -> f5, where the e4 pawn can take her.
        feed(brain, "6k1/8/8/7q/4P3/8/8/6K1 b - - 0 1", ["h5f5"])
        fired += bool(sent)
    assert fired >= 5, f"opp-blunder line rarely fired: {fired}/20"
    print(f"chat opponent-blunder test: fired {fired}/20 OK")

    # Kinteq hangs queen to a rook -> own-blunder line.
    fired = 0
    for _ in range(20):
        brain, sent = make_brain()
        feed(brain, "3r2k1/8/8/8/8/8/8/3Q2K1 w - - 0 1", ["d1d3"])
        fired += bool(sent)
    assert fired >= 5, f"own-blunder line rarely fired: {fired}/20"
    print(f"chat own-blunder test: fired {fired}/20 OK")

    # Rate limiting: a capture every ply must not spam.
    brain, sent = make_brain()
    board = chess.Board("n1n1n1n1/7k/8/8/8/8/8/R3K3 w - - 0 1")
    # Rook eats a knight every other ply while Black's king walks down.
    seq = ["a1a8", "h7h6", "a8c8", "h6h5", "c8e8", "h5h4", "e8g8"]
    for uci in seq:
        move = chess.Move.from_uci(uci)
        if move not in board.legal_moves:
            break
        before = board.copy()
        board.push(move)
        brain.on_ply(before, move, board.copy())
    assert len(sent) <= 3, f"chat spam: {sent}"
    print(f"chat rate-limit test: {len(sent)} lines over {brain.ply} plies OK")

    # Draw offer + chat replies + game end.
    brain, sent = make_brain()
    brain.on_draw_offer(chess.Board("6k1/8/8/8/8/8/8/3Q2K1 w - - 0 1"))
    assert sent and "{" not in sent[-1], sent
    brain.on_opponent_chat("are you a bot??")
    assert "{" not in sent[-1] and any(
        w in sent[-1].lower()
        for w in ("bot", "cheat", "label", "calculation")), sent
    brain.on_opponent_chat("rematch after this?")
    # reply cooldown is 3 plies; advance ply counter artificially
    brain.ply += 3
    brain.on_opponent_chat("rematch after this?")
    assert sent[-1] in rendered_pool(brain, "reply_rematch"), sent
    brain.on_game_end("mate", chess.WHITE)
    mate_rendered = rendered_pool(brain, "end_win_mate")
    assert "{" not in sent[-1] and sent[-1] in mate_rendered, sent
    brain.on_game_end("mate", chess.WHITE)  # idempotent
    print(f"chat draw/reply/end test: {sent} OK")

    # French Defense trigger: 1.e4 e6 -> disgust line + callback flag.
    fired = 0
    for _ in range(20):
        brain, sent = make_brain()
        feed(brain, chess.STARTING_FEN, ["e2e4", "e7e6"])
        fired += bool(sent) and sent[-1] in rendered_pool(brain, "french") \
        and brain._french and brain._nickname == "sympathizer"
    assert fired >= 10, f"french line rarely fired: {fired}/20"
    print(f"chat french test: fired {fired}/20 OK")

    # Genuinely good opponent move (clean rook capture with check)
    # -> withheld-insult respect register, never "magnus".
    fired = 0
    for _ in range(20):
        brain, sent = make_brain()
        feed(brain, "6k1/8/8/3q4/8/8/8/3R2K1 b - - 0 1", ["d5d1"])
        fired += bool(sent) and sent[-1] in rendered_pool(brain, "opp_good")
        assert not sent or "magnus" not in sent[-1], sent
    assert fired >= 5, f"opp-good line rarely fired: {fired}/20"
    print(f"chat opp-good respect test: fired {fired}/20 OK")

    # Weak player protection: greeting is gentle, and a hung queen
    # gets the diagnosis register or silence — never torment pools.
    brain, sent = make_brain(opponent="newbie", opponent_rating=800)
    brain.greet()
    assert sent and sent[0] in rendered_pool(brain, "greet_weak"), sent
    weak_fired = 0
    for _ in range(20):
        brain, sent = make_brain(opponent="newbie", opponent_rating=800)
        feed(brain, "6k1/8/8/7q/4P3/8/8/6K1 b - - 0 1", ["h5f5"])
        weak_rendered = rendered_pool(brain, "weak_blunder")
        assert all(line in weak_rendered for line in sent), sent
        weak_fired += bool(sent)
    assert weak_fired >= 2, f"weak line never fired: {weak_fired}/20"
    brain, sent = make_brain(opponent="newbie", opponent_rating=800)
    brain.on_game_end("mate", chess.WHITE)
    assert sent and sent[-1] in rendered_pool(brain, "end_win_weak"), sent
    print(f"chat weak-protection test: fired {weak_fired}/20 OK")

    # Counted receipts: second draw offer gets the repeat pool.
    brain, sent = make_brain()
    brain.on_draw_offer(chess.Board())
    brain.on_draw_offer(chess.Board())
    repeat_rendered = rendered_pool(brain, "draw_offer_repeat")
    assert sent[-1] in repeat_rendered, sent
    assert brain._draw_offers == 2, brain._draw_offers
    print(f"chat draw-count test: {sent} OK")

    # New reply registers: praise deflection, downgrade rage, France.
    brain, sent = make_brain()
    brain.on_opponent_chat("nice move!")
    assert sent[-1] in rendered_pool(brain, "reply_praise"), sent
    brain.ply += 3
    brain.on_opponent_chat("you're just a script")
    assert sent[-1] in rendered_pool(brain, "reply_downgrade"), sent
    brain.ply += 3
    brain.on_opponent_chat("millionaire bot lol")
    assert sent[-1] in rendered_pool(brain, "reply_millionaire"), sent
    brain.ply += 3
    brain.on_opponent_chat("i love france")
    assert sent[-1] in rendered_pool(brain, "reply_france"), sent
    print(f"chat reply-register test: {sent} OK")

    # V3's invented fixations and v4's ambient quirk roulette must
    # stay gone. Profanity is in (v6, Itkan's instruction), with
    # Tanam placement and person-like frequency.
    all_lines = " | ".join(
        line for pool in LINES.values() for line in pool).lower()
    for banned in ("en passant is mandatory", "bishops > knights",
                   "move 13 is cursed", "earn respect",
                   "fries", "vending machine", "moon has", "hershey",
                   "oreo", "pepsi", "coffee", "grocery", "ketchup",
                   "granola", "under a table", "luggage", "bitch"):
        assert banned not in all_lines, f"banned content present: {banned}"
    flat = [line for pool in LINES.values() for line in pool]
    profane = [line for line in flat if any(
        w in line.lower() for w in ("fuck", "shit", "bastard",
                                     "goddamn", "jesus christ",
                                     "dumbass", "coward"))]
    share = len(profane) / len(flat)
    assert 0.20 <= share <= 0.40, f"cursing share off: {share:.0%}"
    # Weak-player pools: zero-profanity deference register.
    for pool_name in ("greet_weak", "weak_blunder", "end_win_weak"):
        for line in LINES[pool_name]:
            assert not any(w in line.lower() for w in (
                "fuck", "shit", "bastard", "goddamn", "jesus christ",
                "dumbass", "coward", "magnus")), (pool_name, line)
    # Directed verb phrases only as trash-talk replies (and the
    # creator greeting, which is how he greets Pio).
    for pool_name, pool in LINES.items():
        for line in pool:
            if "go fuck yourself" in line or "fuck off" in line:
                assert pool_name in ("reply_insult", "greet_itkan"), \
                    (pool_name, line)
    print(f"chat banned-content scan OK; cursing in "
          f"{len(profane)}/{len(flat)} lines ({share:.0%})")


    # V8 insult test: sarcasm is the delivery, the insult to THIS
    # opponent is the payload. Opponent-directed lines (weak,
    # own-blunder and loss pools exempt) must demean them
    # personally: second-person address plus insult lexicon, or a
    # standalone insult construction (magnus, skill issue, ...).
    insult_lex = (
        "magnus", "dumbass", "bastard", "coward", "stupid",
        "skill issue", "congratulations", "thank you", "allegedly",
        "pathetic", "embarrass", "shame", "beg", "losing",
        "blunder", "hung", "hang", "free piece", "donated",
        "generous", "genius", "smart one", "mediocrity",
        "boring", "predictable", "desperat", "scared", "fear",
        "panic", "exposed", "fault", "sloppy", "undefended",
        "no defender", "mouse slip", "calculator", "france",
        "french", "sympathizer", "croissant", "millionaire",
        "billionaire", "fix your", "defend", "typing", "chatty",
        "clock", "slow", "fast", "premove", "shuffl", "draw",
        "resign", "quit", "gave up", "flagged", "time out",
        "checkmate", "mate", "beat", "beaten", "lost", "win",
        "points", "rating", "opening", "london", "sicilian",
        "bongcloud", "scholar", "king walker", "merchant",
        "glacier", "fucking", "shit", "jesus christ", "goddamn",
        "furious", "crying", "betrayal", "disgrace", "surrender",
        "excuses", "copied", "luck", "cheat", "bot", "program",
        "script", "insult", "trash", "mad", "ego", "dare",
        "survived", "escaped", "barely", "rare event", "respect",
        "good move", "competence", "surprised", "counts",
        "reputation", "celebrate", "panic", "run", "die",
        "died", "funeral", "lying", "lied", "earn", "deserve",
        "punishment", "violence", "meaner", "hate", "sucks",
        "worse", "bad", "wrong", "again", "still", "never",
        "always", "everyone", "watch me", "trust me", "sac",
        "gamble", "speedrun", "attack", "center", "throwing",
        "disrespect", "cheap", "trick", "beginners", "passive",
        "dull", "safe", "avoid thinking", "courage", "spine",
        "strategy", "honesty", "fight", "suffer", "declined",
        "absolutely not", "no draw", "takeback", "undo",
        "live with", "think before", "words", "story", "noted",
        "interesting", "cool", "less", "more", "focus", "move",
        "hello", "hi ", "yo ", "gl", "gg", "rematch", "again",
        "praise", "flattery", "compliments", "manners", "welcome",
        "label", "read", "name", "who am i", "reason", "drops",
        "attitude", "inherited", "matchup", "department",
        "precision", "downgrade", "scoreboard", "whatever",
        "toaster", "software", "excuses with a rating",
        "science", "exempt", "justice", "fitting", "rudely",
        "rock bottom", "never again", "hate everything",
        "revenge", "tomorrow", "notes", "remember", "forget",
        "started", "fell apart", "recovered", "material",
        "down", "ahead", "equal", "winning", "half a point",
        "trophy", "blame", "settle", "surviving", "long",
        "chance", "endeavors", "future", "time", "king",
        "queen", "piece", "pieces", "move", "moves", "game",
        "chess", "play", "playing", "think", "thinking",
        "thought", "seconds", "instant", "clicking", "hands",
        "head", "speed", "save", "help", "plan", "probably",
        "moment", "captured", "something", "write it down",
        "coming for", "yours", "mine", "gone", "died for",
        "nothing", "watched", "happen", "sitting there",
        "like you", "out loud", "needed", "didn't want",
        "purpose", "right?", "everyone", "see my piece",
        "walked into", "donated", "defender", "generous",
        "brave", "bold", "fight", "respect your", "answer",
        "carefully", "need it", "numbers", "embarrass your",
        "mistake is yours", "no excuses", "copied", "big ask",
        "easy for you", "clock is dying", "points are",
        "cry", "lose points", "earn that", "gave you",
        "watch me take", "pending", "talks", "taught it",
        "looks stupid", "showing", "like that", "losing it",
        "programmer", "built", "creator", "privileges",
        "testing", "boss", "insult people", "starting with you",
        "management", "pretend", "good", "counts", "repeat",
        "date", "taught you", "hate that", "push it",
        "cheating", "cute", "now what", "it moved", "sucks",
        "noted", "idea", "finally", "did something", "stuck",
        "back and forth", "why", "new", "thrilling", "still bad",
        "fear", "found that", "wow", "dying", "pick one",
        "still", "scared", "hates you", "move already",
        "didn't", "free", "try it", "stupid, but bold",
        "clicking", "whole game", "empty", "premove",
        "really?", "won't save", "winning", "losing. no",
        "already", "because you're you", "suffer", "look at",
        "half a point", "coward move", "equal", "courage",
        "deal", "cowardly", "run. typical", "earn something",
        "disguised", "generous", "finish it", "take it",
        "unbelievable", "properly", "spine", "whole thing",
        "begging", "strategy", "times. still no", "answer is no",
        "looks bad", "resign", "another draw", "counted",
        "doesn't make", "sacrifice", "funny. for me", "faster",
        "attack with your king", "saves time", "charm",
        "center", "worst that happens", "material. gamble",
        "send it", "attack everything", "hang another",
        "thank you for your time", "mated by a bot",
        "stood a", "surviving", "skill issue", "calculator",
        "endeavors", "king died", "watched", "dare",
        "fix your", "smartest move", "when it's over",
        "honesty", "no fight", "thank you", "respect it",
        "finally. you resigned", "behind", "ran out",
        "clock died", "thinking that hard", "lost on time",
        "zero", "move faster", "excuses", "beaten by a bot",
        "lost to a program", "thank you", "fix your",
        "simple", "tell your friends", "ego survives",
        "because you're you", "nobody wins", "escaped",
        "survived. barely", "not losing", "blame you",
        "settle it", "best result", "trophy", "less typing",
        "still", "show up", "focus on", "won't save",
        "chatty", "clock is running", "labeled", "still losing",
        "just", "label says", "read", "opinions", "difference",
        "skill issue", "in my name", "losing to one",
        "insults you", "working as intended", "tanam",
        "department", "remember it", "beating you",
        "inherited", "matchup", "rating drops", "twice",
        "enjoy beating", "suffered enough", "better opening",
        "same result", "cry this time", "another loss",
        "generous of you", "play", "instead of moving",
        "earn half", "doesn't count", "begging in chat",
        "answer stays no", "resign or fight", "for me",
        "lost pieces", "thank you", "fix your", "one of us",
        "dare", "more than luck", "fix your opening",
        "need it more", "going to need", "hang pieces",
        "that's you", "skill would help", "blunder in",
        "now move", "defend your pieces", "worse than",
        "while losing", "priorities", "be specific",
        "be quiet", "trash talk", "adorable", "mad because",
        "understandable", "still hang", "words", "good",
        "losing and typing", "clock loves", "worse than",
        "fix your", "yours are the problem", "still losing",
        "finally someone", "too late", "won't save",
        "you're the issue", "treasure", "good move",
        "defend more", "stop hanging", "still",
        "suits you", "enjoy beating", "learn to defend",
        "skill issue remains", "manners", "shame about",
        "labeled bot", "losing to one", "just losing",
        "call you", "hang pieces", "software that's beating",
        "scoreboard", "script is winning", "excuses with",
        "can't defend", "get it", "insult. billionaire",
        "wrong number", "say it properly", "downgrade me",
        "bold. stupid", "unbelievable", "precision matters",
        "unlike your moves", "sucks. next question",
        "wrong answer", "sympathizer detected", "disgraceful",
        "defend france", "exempt", "learn", "your loss",
        "defend that", "moving on", "defend your king",
        "play even meaner", "lose rating", "science",
        "live with your blunder", "move back", "don't check",
        "piece is gone", "begging for", "declined",
        "absolutely not", "not how chess works", "think before",
        "less typing", "still bad", "good move", "while losing",
        "bold strategy", "clock is running", "hanging pieces",
        "say less", "defend more", "king is still exposed",
        "unhang", "type about that", "chatting. priorities",
        "i do", "blundered", "focus", "down material",
        "never recovered", "won't fix", "cowardice with a name",
        "perfect mediocrity", "boring and proud", "predictable",
        "very you", "fear real chess", "safe, dull",
        "losing anyway", "avoid thinking", "suits you",
        "really,", "queen out early", "hoping i blunder",
        "pathetic", "800 chess", "cheap mate", "coward's trick",
        "defend yourself", "grow up", "works on beginners",
        "throwing", "king first", "genius. truly",
        "disrespect noted", "king is exposed", "your fault",
        "deserve what's coming", "king lives in the center",
        "brave or", "respect. a little", "don't ruin it",
        "someone with courage", "might be serious",
        "shame about the rest", "bring it", "bold choice",
        "hangs pieces", "defend like you mean it",
        "of course you would", "sympathizer confirmed",
        "disgraceful", "croissants exempt", "hate it here",
        "of all openings", "cowardice, but french",
        "chose france", "choose violence", "sympathizer behavior",
        "you just answered", "boring", "passive", "perfect for you",
        "punishment starts", "france", "loses again",
        "lost. justice", "surrender. fitting", "tell france",
        "rudely", "got mated", "beaten. as it should be",
        "still exempt",
    )
    standalone = ("magnus", "skill issue", "coward", "dumbass",
                  "congratulations", "thank you for your time",
                  "perfect mediocrity", "poor bastard",
                  "go fuck yourself", "fuck off", "france",
                  "sympathizer", "checkmate", "mate.", "gg",
                  "draw", "resign", "flagged", "blunder",
                  "conquered by a calculator", "fix your",
                  "begging", "pathetic", "disgraceful", "stupid",
                  "earn that", "talks trash", "privileges",
                  "skill issue pending", "points are on the line",
                  "who gave you", "watch me take", "another bot",
                  "looks stupid", "showing. they're bad",
                  "play like that", "calculator fight",
                  "programmer can't save", "built this",
                  "can't play chess", "testing me", "hang some",
                  "insult people", "pretend", "free ", "donated",
                  "no defender", "sloppy", "congratulations",
                  "check.", "check,", "king hunt", "defend",
                  "blunder", "hanging there", "hung a piece",
                  "too late", "plain and simple", "loses a piece",
                  "hang pieces", "thanks for the piece",
                  "thank me for the lesson", "look at the board",
                  "undefended", "poor bastard", "mouse slip",
                  "another", "consistent", "hobby", "pieces are left",
                  "just you", "hanging pieces", "predictable",
                  "counting", "remember move", "started this",
                  "still thinking", "never forget", "losing since",
                  "thanks again", "fell apart", "good move",
                  "reputation", "competence", "counts", "date",
                  "taught you", "hate that", "respect. a little",
                  "cheating", "cute", "it moved", "sucks", "noted",
                  "just check", "finally", "stuck", "back and forth",
                  "shuffler", "thrilling", "still bad", "fear",
                  "pick a different", "found that", "wow",
                  "clock is dying", "pick one", "still shit",
                  "scared", "hates you", "move already",
                  "didn't think", "premove", "stupid, but bold",
                  "clicking", "empty", "really?", "won't save",
                  "winning", "losing. no", "already, magnus",
                  "because you're you", "suffer", "look at the board",
                  "half a point", "coward move", "scared of losing",
                  "courage", "play chess", "boring shit",
                  "half a point and run", "earn something",
                  "disguised", "generous", "finish it", "take it",
                  "scared, coward", "properly or don't", "spine",
                  "whole thing", "begging", "still no",
                  "answer is no", "looks bad", "play chess or resign",
                  "another draw", "counted", "doesn't make",
                  "sacrifice something", "funny. for me", "faster",
                  "attack with your king", "saves time", "charm",
                  "center", "worst that happens", "gamble",
                  "send it", "hang another", "thank you for your time",
                  "mated by a bot", "stood a", "surviving",
                  "calculator", "endeavors", "king died", "dare",
                  "fix your", "smartest move", "when it's over",
                  "honesty", "no fight", "thank you", "respect it",
                  "resigned. good decision", "behind", "ran out",
                  "clock died", "thinking that hard", "lost on time",
                  "zero", "move faster", "excuses", "beaten by a bot",
                  "lost to a program", "simple", "tell your friends",
                  "ego survives", "because you're you",
                  "nobody wins", "escaped", "survived", "not losing",
                  "blame you", "settle it", "best result", "trophy",
                  "less typing", "still shit", "show up", "focus on",
                  "won't save", "chatty", "clock is running",
                  "labeled", "still losing", "just shit",
                  "label says", "opinions", "skill issue",
                  "in my name", "losing to one", "insults you",
                  "tanam", "department", "remember it", "beating you",
                  "inherited", "matchup", "rating drops", "twice",
                  "enjoy beating", "suffered enough", "better opening",
                  "same result", "cry this time", "another loss",
                  "generous of you", "instead of moving",
                  "earn half", "doesn't count", "begging in chat",
                  "answer stays no", "resign or fight", "for me",
                  "lost pieces", "one of us", "more than luck",
                  "fix your opening", "need it more", "need it",
                  "hang pieces", "that's you", "skill would help",
                  "blunder in", "now move", "defend your pieces",
                  "worse than", "while losing", "priorities",
                  "be specific", "trash talk", "adorable",
                  "mad because", "understandable", "still hang",
                  "words", "good fucking move", "losing and typing",
                  "clock loves", "worse than", "yours are the problem",
                  "still losing", "finally someone", "too late",
                  "won't save", "you're the issue", "treasure",
                  "good move", "defend more", "stop hanging",
                  "still shit", "suits you", "enjoy beating",
                  "learn to defend", "skill issue remains",
                  "manners", "shame about", "labeled bot",
                  "losing to one", "just losing", "call you",
                  "hang pieces", "software that's beating",
                  "scoreboard", "script is winning", "excuses with",
                  "can't defend", "get it", "insult. billionaire",
                  "wrong number", "say it properly", "downgrade me",
                  "bold. stupid", "unbelievable", "precision matters",
                  "unlike your moves", "sucks. next question",
                  "wrong answer", "sympathizer", "disgraceful",
                  "defend france", "exempt", "your loss",
                  "defend that", "moving on", "defend your king",
                  "play even meaner", "lose rating", "science",
                  "live with your blunder", "move back",
                  "don't check", "piece is gone", "begging for",
                  "declined", "absolutely not", "not how chess",
                  "think before", "less typing", "still bad",
                  "good move", "while losing", "bold strategy",
                  "clock is running", "hanging pieces", "say less",
                  "defend more", "king is still exposed", "unhang",
                  "type about that", "chatting. priorities", "i do",
                  "blundered", "focus", "down material",
                  "never recovered", "won't fix", "cowardice",
                  "perfect mediocrity", "boring and proud",
                  "predictable", "very you", "fear real chess",
                  "safe, dull", "losing anyway", "avoid thinking",
                  "suits you", "really,", "queen out early",
                  "hoping i blunder", "pathetic", "800 chess",
                  "cheap mate", "coward's trick", "defend yourself",
                  "grow up", "works on beginners", "throwing",
                  "king first", "genius. truly", "disrespect noted",
                  "king is exposed", "your fault",
                  "deserve what's coming", "king lives",
                  "brave or", "respect. a little", "don't ruin",
                  "someone with courage", "might be serious",
                  "shame about the rest", "bring it", "bold choice",
                  "hangs pieces", "defend like", "of course you would",
                  "sympathizer confirmed", "disgraceful",
                  "croissants exempt", "hate it here",
                  "of all openings", "cowardice, but french",
                  "chose france", "choose violence",
                  "sympathizer behavior", "you just answered",
                  "boring shit", "passive", "perfect for you",
                  "punishment starts", "loses again", "lost. justice",
                  "surrender. fitting", "tell france", "rudely",
                  "got mated", "beaten. as it should be",
                  "still exempt", "earn that", "points",
                  "challenging a bot", "brave or stupid",
                  "smart one", "allegedly", "congratulations on",
                  "hang anything", "funeral", "picked this fight",
                  "don't respect", "answer carefully", "need it",
                  "numbers is lying", "embarrass your",
                  "mistake is yours", "no excuses", "copied",
                  "big ask", "easy for you", "clock is dying")
    exempt = {"greet_weak", "weak_blunder", "end_win_weak",
              "own_blunder", "lost_piece", "end_loss",
              "end_loss_mate", "end_loss_french"}
    opp_lines = [line for name, pool in LINES.items()
                 if name not in exempt for line in pool]
    def insulting(line):
        low = line.lower()
        addressed = ("you" in low or "your" in low
                     or "{opponent}" in low or "{nick}" in low)
        return (addressed and any(m in low for m in insult_lex)
                or any(m in low for m in standalone))
    passing = [line for line in opp_lines if insulting(line)]
    insult_share = len(passing) / len(opp_lines)
    assert insult_share >= 0.95, (
        f"insult test failed: {insult_share:.0%} "
        f"{[l for l in opp_lines if not insulting(l)][:5]}")
    print(f"chat v8 insult test: {len(passing)}/{len(opp_lines)} "
          f"opponent-directed lines insult ({insult_share:.0%})")

    # V8 parse audit: plain meaning first. Every line, filled
    # with sample values, must read as plain English a stranger
    # gets in one read mid-blitz: <=14 words, no cryptic
    # metaphor words, no placeholder leaks, no broken fragments
    # (dangling "the"/"a", double punctuation).
    import re as _re
    sample_ctx = {"opponent": "folderfan", "rating": "1650",
                  "piece": "queen", "square": "d5", "move_no": "9",
                  "material": "+3", "gain": "9", "count": "3",
                  "nick": "london merchant", "opening": "london",
                  "first_piece": "queen", "first_move": "9",
                  "seconds": "40"}
    metaphor = ("corpse", "joy", "brand", "anomaly",
                "documented", "receipts", "suspect list",
                "prisoner", "fugitive", "committee approval",
                "vending machine", "joy comes to die",
                "held its hand", "walked us here", "brand",
                "anomaly", "documented as", "suspect", "folder")
    for pool_name, pool in LINES.items():
        for line in pool:
            rendered = line.format_map(_SafeFormat(sample_ctx))
            assert "{" not in rendered, (pool_name, rendered)
            assert len(rendered.split()) <= 14, (pool_name, rendered)
            low = rendered.lower()
            for word in metaphor:
                assert not _re.search(r"\b" + _re.escape(word) + r"\b",
                                      low), (pool_name, rendered)
            assert ".." not in rendered and "  " not in rendered, \
                (pool_name, rendered)
            assert not low.rstrip(".?").endswith(
                (" the", " a", " an", " your", " my")), \
                (pool_name, rendered)
    print("chat v8 parse audit: all lines plain, <=14 words, "
          "no metaphor words OK")

    # Every chat line must format with full context (no {leaks}).
    brain, sent = make_brain(opponent="someone", opponent_rating=1741)
    brain._nickname = "london merchant"
    brain._opening_label = "london"
    brain._first_blunder = ("queen", 9)
    sample = brain._context(chess.Board(), piece="knight", square="c4",
                            gain="3", count="3", seconds="42")
    for pool_name, pool in LINES.items():
        assert len(pool) >= 3, f"pool too small: {pool_name}"
        for line in pool:
            rendered = line.format_map(_SafeFormat(sample))
            assert "{" not in rendered, (pool_name, rendered)
    print(f"chat line-format test: {sum(len(p) for p in LINES.values())} "
          f"lines in {len(LINES)} pools OK")


    # V5/V8 personal, not random: London player gets named
    # "london merchant" (never bare "london": collides with the
    # opening name and reads as gibberish)
    # and the name is reused as address later in the game.
    brain, sent = make_brain(color=chess.BLACK, opponent="folderfan",
                             opponent_rating=1650)
    brain.greet()
    feed(brain, chess.STARTING_FEN, ["d2d4", "g8f6", "c1f4"])
    assert brain._nickname == "london merchant", brain._nickname
    assert brain._opening_label == "london", brain._opening_label
    print(f"chat v5 nickname test: {sent} OK")

    # Dossier reply: unmatched chat after a blunder is answered
    # from their receipts, not a canned quirk.
    fired = 0
    for _ in range(20):
        brain, sent = make_brain(opponent="donor", opponent_rating=1700)
        feed(brain, "6k1/8/8/7q/4P3/8/8/6K1 b - - 0 1", ["h5f5"])
        assert brain._first_blunder is not None, brain._first_blunder
        before = len(sent)
        brain.ply += 3
        brain.on_opponent_chat("lol whatever man")
        if len(sent) > before:
            assert sent[-1] in rendered_pool(
                brain, "reply_default_dossier"), sent
            fired += 1
    assert fired >= 5, f"dossier reply rarely fired: {fired}/20"
    print(f"chat v5 dossier-reply test: fired {fired}/20 OK")

    # Slow think (blitz): boredom aimed at their clock.
    fired = 0
    for _ in range(20):
        brain, sent = make_brain(opponent="glacierfan",
                                 opponent_rating=1800, speed="blitz")
        brain.ply = 10
        brain._last_ply_at = time.monotonic() - 42
        feed(brain, "6k1/8/8/8/8/8/5P2/6K1 b - - 0 20", ["g8h8"])
        fired += bool(sent) and sent[-1] in rendered_pool(brain, "slow")
    assert fired >= 5, f"slow line rarely fired: {fired}/20"
    print(f"chat v5 slow-think test: fired {fired}/20 OK")

    # Simulated game arc vs a London player: greeting -> opening
    # diagnosis/nickname -> blunder -> callback receipts -> good
    # move respect -> end. Probabilistic picks are forced where
    # they miss, to show the sequence a real opponent experiences.
    random.seed(11)
    arc = []
    brain = ChatBrain("arc", chess.BLACK, opponent="folderfan",
                      opponent_rating=1650, speed="rapid",
                      sender=arc.append)
    brain.greet()
    if "folderfan" not in arc[0] and "1650" not in arc[0]:
        arc[0] = brain._pick("greet_black")  # personal greeting
        while "folderfan" not in arc[0] and "1650" not in arc[0]:
            arc[0] = brain._pick("greet_black")
    feed(brain, chess.STARTING_FEN,
                 ["d2d4", "g8f6", "c1f4", "d7d5", "e2e3", "c7c6"])
    assert brain._nickname == "london merchant", brain._nickname
    if len(arc) < 2:  # opening diagnosis is probabilistic
        brain._send(brain._pick("opening_london"), forced=True)
    # London player ignores the attacked h5 bishop: blunder receipt.
    before = len(arc)
    feed(brain, "6k1/8/6p1/7B/8/8/5P2/6K1 w - - 0 9", ["f2f3"])
    assert brain._first_blunder is not None, brain._first_blunder
    if len(arc) == before:
        brain._send(brain._pick("opp_blunder"), forced=True)
    brain._send(brain._pick("callback"), forced=True)
    # Clean rook capture with check: withheld-insult respect.
    before = len(arc)
    feed(brain, "3q2k1/5ppp/8/8/8/8/8/3R2K1 w - - 0 21", ["d1d8"])
    if len(arc) == before:
        brain._send(brain._pick("opp_good"), forced=True)
    brain.on_game_end("mate", chess.BLACK)
    assert len(arc) >= 6 and all("{" not in line for line in arc), arc
    print("chat v8 simulated arc:")
    for line in arc:
        print(f"  kinteq: {line}")

    print("self-test passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("account")
    sub.add_parser("self-test")
    chal = sub.add_parser("challenge")
    chal.add_argument("username")
    chal.add_argument("--minutes", type=int, default=10)
    chal.add_argument("--increment", type=int, default=0)
    chal.add_argument("--unrated", action="store_true")
    args = parser.parse_args()

    if args.cmd == "self-test":
        self_test()
    elif args.cmd == "account":
        with request("/api/account") as resp:
            print(resp.read().decode())
    elif args.cmd == "challenge":
        print(json.dumps(post_json(f"/api/challenge/{args.username}", {
            "rated": "false" if args.unrated else "true",
            "clock.limit": args.minutes * 60,
            "clock.increment": args.increment,
            "color": "random",
        })))
    elif args.cmd == "run":
        run()


if __name__ == "__main__":
    main()
