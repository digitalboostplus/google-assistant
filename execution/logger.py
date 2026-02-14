import json
import os
from datetime import datetime, timezone

def log_action(nfs_path: str, action_type: str, details: str, notes: str = ""):
    """Append an action log to a persistent JSONL or JSON file on NFS."""
    log_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action_type": action_type,
        "details": details,
        "notes": notes
    }
    
    log_file = os.path.join(nfs_path, "activity_log.jsonl")
    
    # In Modal, we write to the NFS mount point
    try:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(log_entry) + "\n")
    except Exception as e:
        print(f"Failed to log action: {e}")

def update_learning_patterns(nfs_path: str, category: str, pattern: dict):
    """
    Experimental: Store user interest patterns.
    """
    learning_file = os.path.join(nfs_path, "learning_patterns.json")
    
    data = {"patterns": []}
    if os.path.exists(learning_file):
        try:
            with open(learning_file, "r") as f:
                data = json.load(f)
        except:
            pass
            
    data["patterns"].append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "category": category,
        "pattern": pattern
    })
    
    with open(learning_file, "w") as f:
        json.dump(data, f, indent=2)

def track_interest(nfs_path: str, domain: str, reason: str, score: int = 1):
    """
    Track user interest in a specific domain.
    score > 0: Increased interest (e.g., replied, labeled important)
    score < 0: Decreased interest (e.g., ignored, archived immediately)
    """
    interest_file = os.path.join(nfs_path, "user_interests.json")
    
    interests = {}
    if os.path.exists(interest_file):
        try:
            with open(interest_file, "r") as f:
                interests = json.load(f)
        except:
            pass
            
    if domain not in interests:
        interests[domain] = {"score": 0, "history": []}
        
    interests[domain]["score"] += score
    interests[domain]["history"].append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "delta": score
    })
    
    # Cap history to last 50 entries
    interests[domain]["history"] = interests[domain]["history"][-50:]
    
    with open(interest_file, "w") as f:
        json.dump(interests, f, indent=2)

