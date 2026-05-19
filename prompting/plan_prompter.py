import os 
import json
import pickle 
import requests
import numpy as np
from rocobench.envs import MujocoSimEnv, EnvState
import openai
from datetime import datetime
from .feedback import FeedbackManager
from .parser import LLMResponseParser
from typing import List, Tuple, Dict, Union, Optional, Any

PATH_PLAN_INSTRUCTION="""
[How to plan PATH]
Each <coord> is a tuple (x,y,z) for gripper location, follow these steps to plan:
1) Decide target location (e.g. an object you want to pick), and your current gripper location.
2) Plan a list of <coord> that move smoothly from current gripper to the target location.
3) The <coord>s must be evenly spaced between start and target.
4) Each <coord> must not collide with other robots, and must stay away from table and objects.  
[How to Incoporate [Enviornment Feedback] to improve plan]
    If IK fails, propose more feasible step for the gripper to reach. 
    If detected collision, move robot so the gripper and the inhand object stay away from the collided objects. 
    If collision is detected at a Goal Step, choose a different action.
    To make a path more evenly spaced, make distance between pair-wise steps similar.
        e.g. given path [(0.1, 0.2, 0.3), (0.2, 0.2. 0.3), (0.3, 0.4. 0.7)], the distance between steps (0.1, 0.2, 0.3)-(0.2, 0.2. 0.3) is too low, and between (0.2, 0.2. 0.3)-(0.3, 0.4. 0.7) is too high. You can change the path to [(0.1, 0.2, 0.3), (0.15, 0.3. 0.5), (0.3, 0.4. 0.7)] 
    If a plan failed to execute, re-plan to choose more feasible steps in each PATH, or choose different actions.
"""

ACTION_OUTPUT_REMINDER = """
[Strict Output Format]
Your final answer must end with exactly one EXECUTE block in this shape:
EXECUTE
NAME <robot1> ACTION <action>
NAME <robot2> ACTION <action>
...
Do not add any explanation, numbering, notes, markdown fences, or extra text after EXECUTE.
If you are not ready to finalize, do not output EXECUTE.
"""



def get_chat_prompt(env: MujocoSimEnv):
    robot_names = env.get_sim_robots().keys()
    talk_order_str = ",".join([f"[{name}]" for name in robot_names])
    chat_prompt = f"""
The robots discuss to find the best strategy. They carefully analyze others' responses and use [Environment Feedback] to improve their plan. 
They talk in order {talk_order_str}...
Only discuss the current round. Do not write a script for future rounds.
Each response should converge to exactly one candidate plan for the current round.
Treat [Action Options] as a hard interface definition, not a loose suggestion.
Before proposing any action, first check that every robot's action stays within that robot's reach and task constraints.
For each robot, verify action feasibility at the action-domain level:
- `PICK <object> PLACE <location>` means the same robot must be able to reach the named object now and also be allowed to place it at the named location now.
- `WAIT` means the robot intentionally does nothing this round.
Use `WAIT` only as a last resort: a robot may choose `WAIT` only if it has no legal current-round action that makes task progress.
Reject any candidate plan that asks a robot to pick from an unreachable place, place to an unreachable place, or use an action format outside [Action Options].
Keep the discussion broad and constraint-driven. Do not hard-code a task-specific script or force a prewritten solution.
Use [Environment Feedback] only to make local fixes to the current candidate plan. Do not rewrite the whole discussion unless necessary.
Keep the mechanism where the discussion ends with one unified plan agreed by everyone.
The final unified plan must assign exactly one valid action to each robot for the current round, and all action lines must be mutually consistent.
Once the current-round plan is clear, stop the discussion and output exactly one final `EXECUTE` block at the end by **strictly** following [Action Output Instruction].
`EXECUTE` can appear only once and must be at the very end of the response.
After `EXECUTE`, include only exactly one action line per robot and nothing else.
Follow [Strict Output Format] exactly.
Their entire discussion and final plan are:
    """
    return chat_prompt 


def get_plan_prompt(env: MujocoSimEnv):
    return """
Reason about the task step-by-step, and find the best strategy to coordinate the robots. Propose a plan of **exactly** one action per robot.
Use [Environment Feedback] to improve your plan. Strictly follow [Action Output Instruction] to format and output the plan.
Follow [Strict Output Format] exactly.
Your reasoning and final plan output are:
    """
    

class SingleThreadPrompter:
    """
    At each round, queries LLM once for each action plan, 
    query again with environment feedback if the action plan cannot be executed
    """
    def __init__(
        self, 
        env: MujocoSimEnv,
        parser: LLMResponseParser, 
        feedback_manager: FeedbackManager,
        comm_mode: str = "plan", # or chat
        use_waypoints: bool = False,
        use_history: bool = True,
        max_api_queries: int = 3,
        num_replans: int = 3,
        debug_mode: bool = False,   
        temperature: float = 0,
        max_tokens: int = 1000, 
        llm_source: str = "gpt-4",
    ):
        self.env = env 
        self.robot_agent_names = env.get_sim_robots().keys()
        self.feedback_manager = feedback_manager
        self.parser = parser
        self.comm_mode = comm_mode
        self.max_api_queries = max_api_queries
        self.num_replans = num_replans
        self.debug_mode = debug_mode 
        self.use_waypoints = use_waypoints
        self.use_history = use_history
        self.temperature = temperature
        self.llm_source = llm_source
        self.max_tokens = max_tokens

        self.round_history = [] # [obs_t, action_t] but only if action_t got executed
        self.failed_plans = [] # could inherit from previous round if the final plan failed to execute in env.
        self.response_history = [] # [response_t]

    def normalize_response_text(self, response: str) -> str:
        if response is None:
            return ""
        return response.strip()

    def save_state(self, save_path, fname = 'prompter_state.pkl'):
        state_dict = dict(
            round_history=self.round_history,
            failed_plans=self.failed_plans,
        )
        save_path = os.path.join(save_path, fname)
        with open(save_path, "wb") as f:
            pickle.dump(state_dict, f)

    def load_state(self, load_path, fname = 'prompter_state.pkl'):
        load_path = os.path.join(load_path, fname)
        with open(load_path, "rb") as f:
            state_dict = pickle.load(f)
        self.round_history = state_dict["round_history"]
        self.failed_plans = state_dict["failed_plans"]

    def compose_round_history(self):
        if len(self.round_history) == 0:
            return ""
        ret = "[History]\n"
        for i, history in enumerate(self.round_history):
            ret += f"== Round#{i} ==\n{history}"
        ret += f"== Current Round ==\n"
        return ret
        
    def compose_system_prompt(
        self,
        obs_desp: str,
        plan_feedbacks: List[str] = [], 
        ):
        
        task_desp = self.env.describe_task_context() # should include task rules
        action_desp = self.env.get_action_prompt()
        if self.use_waypoints:
            action_desp += PATH_PLAN_INSTRUCTION

        full_prompt = f"{task_desp}\n{action_desp}\n" 
        full_prompt += ACTION_OUTPUT_REMINDER + "\n"
        
        if self.use_history:
            history_desp = self.compose_round_history() 
            full_prompt += history_desp + "\n" 
        
        full_prompt += obs_desp + "\n"

        if len(self.failed_plans) > 0:
            execute_feedback = "Plans below failed to execute, improve them to avoid collision and smoothly reach the targets:\n"
            execute_feedback += "\n".join(self.failed_plans) 
            full_prompt += execute_feedback + "\n"

        if len(plan_feedbacks) > 0:
            feedback_prompt = "Previous Plans Require Improvement:\n"
            feedback_prompt += "\n".join(plan_feedbacks) + "\n"
            full_prompt += feedback_prompt
        
        if self.comm_mode == "plan":
            comm_prompt = get_plan_prompt(self.env)
        elif self.comm_mode == "chat":
            comm_prompt = get_chat_prompt(self.env) 
        else:
            raise NotImplementedError
        full_prompt += comm_prompt

        return full_prompt 

    def prompt_one_round(self, obs: EnvState, save_path: str = ""): 
        plan_feedbacks = []
        response_history = []
        last_failed_response = None
        obs_desp = self.env.describe_obs(obs)
        for i in range(self.num_replans): 
            system_prompt = self.compose_system_prompt(obs_desp, plan_feedbacks)
            response, usage = self.query_once(
                system_prompt, user_prompt=""
                ) # NOTE: single_thread doesn't use user role
            response_history.append(response)
            
            timestamp = datetime.now().strftime("%m%d-%H%M")
            tosave = [ 
                    {
                        "sender": "SystemPrompt",
                        "message": system_prompt,
                    },
                    {
                        "sender": "UserPrompt",
                        "message": "",
                    },
                    {
                        "sender": "Planner",
                        "message": response,
                    },
                    usage,
                ]
            fname = f'{save_path}/replan{i}_{timestamp}.json'
            json.dump(tosave, open(fname, 'w'))  
            
            curr_feedback = "None"
            parse_succ = False
            llm_plans = []
            normalized_response = self.normalize_response_text(response)
            if last_failed_response is not None and normalized_response == last_failed_response:
                curr_feedback = (
                    "[Environment Feedback]:\n"
                    "The previous output already failed. Your next output must be different from that failed output.\n"
                    "Do not repeat the same EXECUTE block unchanged.\n"
                    "Still keep the final answer in the exact EXECUTE format.\n"
                    f"- Previous Failed Output:\n{response}"
                )
                plan_feedbacks.append(curr_feedback)
                ready_to_execute = False
            # try parsing 
            else:
                parse_succ, parsed_str, llm_plans = self.parser.parse(obs, response)
                if not parse_succ:
                    execute_str = "EXECUTE" + response.split("EXECUTE")[-1]
                    curr_feedback = f"""
Parsing failed! {parsed_str}
Previous response: {execute_str}
Re-format to strictly follow [Action Output Instruction]!
Required exact shape:
EXECUTE
NAME <robot1> ACTION <action>
NAME <robot2> ACTION <action>
...
No extra text after EXECUTE.
Your next output must be different from this failed response. Do not repeat it unchanged.
                """
                    ready_to_execute = False
                else:
                    ready_to_execute = True
                    for j, llm_plan in enumerate(llm_plans):
                        ready_to_execute, env_feedback = self.feedback_manager.give_feedback(llm_plan)
                        if not ready_to_execute:
                            curr_feedback = env_feedback
                            break
            
            plan_feedbacks.append(curr_feedback)
            tosave = [
                {
                    "sender": "Feedback",
                    "message": curr_feedback,
                },
                {
                    "sender": "Action",
                    "message": (response if not parse_succ else llm_plans[0].get_action_desp()),
                },
            ]
            timestamp = datetime.now().strftime("%m%d-%H%M")
            fname = f'{save_path}/replan{i}_feedback_{timestamp}.json'
            json.dump(tosave, open(fname, 'w')) 

            if ready_to_execute:
                plan_str = parsed_str
                break  
            last_failed_response = normalized_response
        self.response_history = response_history
        return ready_to_execute, llm_plans, plan_feedbacks, response_history


    def query_once(self, system_prompt, user_prompt=""):
        response = None
        usage = None   
        print('======= system prompt ======= \n ', system_prompt)
        print('======= user prompt ======= \n ', user_prompt)

        if self.debug_mode: # query human user input
            response = "EXECUTE\n"
            for aname in self.robot_agent_names:
                action = input(f"Enter action for {aname}:\n")
                response += f"NAME {aname} ACTION {action}\n"
            return response, dict()


        for n in range(self.max_api_queries):
            print('querying {}th time'.format(n))
            try:
                base_url = (os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
                if base_url.endswith("/v1"):
                    base_url = base_url[:-3]
                model_name = "llama3.3:70b" if self.llm_source == "llama3.3:80b" else self.llm_source
                messages = [{"role": "system", "content": system_prompt}]
                if user_prompt.strip():
                    messages.append({"role": "user", "content": user_prompt})
                else:
                    messages.append({"role": "user", "content": "Follow the instructions above and answer directly."})
                payload = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": self.temperature,
                    "max_tokens": self.max_tokens,
                }
                api_response = requests.post(
                    f"{base_url}/v1/chat/completions",
                    json=payload,
                    timeout=float(os.getenv("OLLAMA_TIMEOUT", "300")),
                )
                api_response.raise_for_status()
                result = api_response.json()
                response = result["choices"][0]["message"]["content"]
                if not response.strip():
                    raise RuntimeError("Empty response from Ollama")
                usage = {
                    "model": result.get("model", model_name),
                    "prompt_tokens": result.get("usage", {}).get("prompt_tokens"),
                    "completion_tokens": result.get("usage", {}).get("completion_tokens"),
                    "total_tokens": result.get("usage", {}).get("total_tokens"),
                }

                print('======= response ======= \n ', response)
                print('======= usage ======= \n ', usage)
                break
            except Exception as exc:
                print(f"API error, try again: {exc}")
            continue
        return response, usage

    

    def post_execute_update(self, obs_desp: str, execute_success: bool, parsed_plan: str):
        if execute_success: 
            # clear failed plans, count the previous execute as full past round in history
            self.failed_plans = []
            self.round_history.append(
                f"[Executed Action]\n{parsed_plan}"
            )
        else:
            self.failed_plans.append(
                parsed_plan
            )
        return

    def post_episode_update(self):
        # clear for next episode
        self.round_history = []
        self.failed_plans = [] 
        self.response_history = []
