import os 
import time
import json
import pickle 
import openai
import requests
import numpy as np
from datetime import datetime
from os.path import join
from typing import List, Tuple, Dict, Union, Optional, Any
from rocobench.subtask_plan import LLMPathPlan
from rocobench.rrt_multi_arm import MultiArmRRT
from rocobench.envs import MujocoSimEnv, EnvState 
from .feedback import FeedbackManager
from .parser import LLMResponseParser


PATH_PLAN_INSTRUCTION="""
[Path Plan Instruction]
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

CHAT_RESPONSE_CONTRACT = """
[Chat Response Contract]
- Only discuss the current round. Do not write a script for future rounds.
- Each response must converge to exactly one candidate plan for the current round.
- Treat [Action Options] as a hard interface definition.
- Before proposing any action, first check that every robot's action stays within that robot's reach and task constraints.
- For every `PICK <object> PLACE <location>` candidate, verify that the same robot can reach the object now and can legally place it at the named location now.
- Use `WAIT` only as a last resort: a robot may choose `WAIT` only if it has no legal current-round action that makes task progress.
- Reject any candidate plan that uses unreachable picks, unreachable places, or invalid action formats.
- Use [Environment Feedback] only for local fixes to the current candidate plan. Do not rewrite the whole discussion unless necessary.
- If the previous final output failed, the next final output must be different from that failed output. Do not repeat the same EXECUTE block unchanged.
- Keep the mechanism where the discussion ends with one unified plan agreed by everyone.
- Once the current-round plan is clear, stop discussing and output exactly one final `EXECUTE` block.
- `EXECUTE` can appear only once, must be at the very end of the response, and after it there can only be exactly one action line per robot with no extra explanation.
- Follow [Strict Output Format] exactly.
"""

class DialogPrompter:
    """
    Each round contains multiple prompts, query LLM once per each agent 
    """
    def __init__(
        self,
        env: MujocoSimEnv,
        parser: LLMResponseParser,
        feedback_manager: FeedbackManager, 
        max_tokens: int = 512, 
        debug_mode: bool = False,
        use_waypoints: bool = False,
        robot_name_map: Dict[str, str] = {"panda": "Bob"},
        num_replans: int = 3, 
        max_calls_per_round: int = 10,
        use_history: bool = True,  
        use_feedback: bool = True,
        temperature: float = 0,
        llm_source: str = "gpt-4"
    ):
        self.max_tokens = max_tokens
        self.debug_mode = debug_mode
        self.use_waypoints = use_waypoints
        self.use_history = use_history
        self.use_feedback = use_feedback
        self.robot_name_map = robot_name_map
        self.robot_agent_names = list(robot_name_map.values())
        self.num_replans = num_replans
        self.env = env
        self.feedback_manager = feedback_manager
        self.parser = parser
        self.round_history = []
        self.failed_plans = [] 
        self.latest_chat_history = []
        self.max_calls_per_round = max_calls_per_round 
        self.temperature = temperature
        self.llm_source = llm_source

    def normalize_response_text(self, response: str) -> str:
        if response is None:
            return ""
        return response.strip()

    def compose_system_prompt(
        self, 
        obs: EnvState, 
        agent_name: str,
        chat_history: List = [], # chat from previous replan rounds
        current_chat: List = [],  # chat from current round, this comes AFTER env feedback 
        feedback_history: List = []
    ) -> str:
        task_desp = self.env.describe_task_context()
        action_desp = self.env.get_action_prompt()
        if self.use_waypoints:
            action_desp += PATH_PLAN_INSTRUCTION
        agent_prompt = self.env.get_agent_prompt(obs, agent_name)
        
        round_history = self.get_round_history() if self.use_history else ""

        execute_feedback = ""
        if len(self.failed_plans) > 0:
            execute_feedback = "Plans below failed to execute, improve them to avoid collision and smoothly reach the targets:\n"
            execute_feedback += "\n".join(self.failed_plans) + "\n"

        chat_history = "[Previous Chat]\n" + "\n".join(chat_history) if len(chat_history) > 0 else ""
            
        system_prompt = f"{task_desp}\n{action_desp}\n{ACTION_OUTPUT_REMINDER}\n{round_history}\n{execute_feedback}{agent_prompt}\n{CHAT_RESPONSE_CONTRACT}\n{chat_history}\n" 
        
        if self.use_feedback and len(feedback_history) > 0:
            system_prompt += "\n".join(feedback_history)
        
        if len(current_chat) > 0:
            system_prompt += "[Current Chat]\n" + "\n".join(current_chat) + "\n"

        return system_prompt 

    def get_round_history(self):
        if len(self.round_history) == 0:
            return ""
        ret = "[History]\n"
        for i, history in enumerate(self.round_history):
            ret += f"== Round#{i} ==\n{history}\n"
        ret += f"== Current Round ==\n"
        return ret
    
    def prompt_one_round(self, obs: EnvState, save_path: str = ""): 
        plan_feedbacks = []
        chat_history = []
        last_failed_response = None
        for i in range(self.num_replans):
            final_agent, final_response, agent_responses = self.prompt_one_dialog_round(
                obs,
                chat_history,
                plan_feedbacks,
                replan_idx=i,
                save_path=save_path,
            )
            chat_history += agent_responses

            curr_feedback = "None"
            parse_succ = False
            llm_plans = []
            normalized_response = self.normalize_response_text(final_response)
            if last_failed_response is not None and normalized_response == last_failed_response:
                curr_feedback = (
                    "[Environment Feedback]:\n"
                    "The previous final output already failed. The next final output must be different from that failed output.\n"
                    "Do not repeat the same EXECUTE block unchanged.\n"
                    "Still keep the final answer in the exact EXECUTE format.\n"
                    f"- Previous Failed Output:\n{final_response}"
                )
                ready_to_execute = False
            else:
                parse_succ, parsed_str, llm_plans = self.parser.parse(obs, final_response)
                if not parse_succ:
                    curr_feedback = f"""
This previous response from [{final_agent}] failed to parse!: '{final_response}'
{parsed_str} Re-format to strictly follow [Action Output Instruction]!
Required exact shape:
EXECUTE
NAME <robot1> ACTION <action>
NAME <robot2> ACTION <action>
...
No extra text after EXECUTE.
Your next final output must be different from this failed response. Do not repeat it unchanged."""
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
                    "message": (final_response if not parse_succ else llm_plans[0].get_action_desp()),
                },
            ]
            timestamp = datetime.now().strftime("%m%d-%H%M")
            fname = f'{save_path}/replan{i}_feedback_{timestamp}.json'
            json.dump(tosave, open(fname, 'w')) 

            if ready_to_execute: 
                break  
            else:
                print(curr_feedback)
            last_failed_response = normalized_response
        self.latest_chat_history = chat_history
        return ready_to_execute, llm_plans, plan_feedbacks, chat_history
   
    def prompt_one_dialog_round(
        self, 
        obs, 
        chat_history, 
        feedback_history, 
        replan_idx=0,
        save_path='data/',
        ):
        """
        keep prompting until an EXECUTE is outputted or max_calls_per_round is reached
        """
        
        agent_responses = []
        usages = []
        dialog_done = False 
        num_responses = {agent_name: 0 for agent_name in self.robot_agent_names}
        n_calls = 0

        while n_calls < self.max_calls_per_round:
            for agent_name in self.robot_agent_names:
                system_prompt = self.compose_system_prompt(
                    obs, 
                    agent_name,
                    chat_history=chat_history,
                    current_chat=agent_responses,
                    feedback_history=feedback_history,   
                    ) 
                
                agent_prompt = f"""You are {agent_name}. Respond for the current round only.
First verify that every proposed action is within the responsible robot's reach and task constraints.
If the plan is not settled, discuss only one current-round candidate plan and end with PROCEED.
If the plan is settled, output exactly one final EXECUTE block at the very end with the single unified plan and nothing after it.
Follow the exact final shape:
EXECUTE
NAME <robot1> ACTION <action>
NAME <robot2> ACTION <action>
...
No extra text after EXECUTE.
Your response is:"""
                if n_calls == self.max_calls_per_round - 1:
                    agent_prompt = f"""
You are {agent_name}, this is the last call. Only discuss the current round, incorporate the previous discussion into one unified current-round plan, verify every action is within the responsible robot's reach and task constraints, then end your response with exactly one final EXECUTE block and nothing after it.
Follow the exact final shape:
EXECUTE
NAME <robot1> ACTION <action>
NAME <robot2> ACTION <action>
...
No extra text after EXECUTE.
Your response is:
                    """
                response, usage = self.query_once(
                    system_prompt, 
                    user_prompt=agent_prompt, 
                    max_query=3,
                    )
                
                tosave = [ 
                    {
                        "sender": "SystemPrompt",
                        "message": system_prompt,
                    },
                    {
                        "sender": "UserPrompt",
                        "message": agent_prompt,
                    },
                    {
                        "sender": agent_name,
                        "message": response,
                    },
                    usage,
                ]
                timestamp = datetime.now().strftime("%m%d-%H%M")
                fname = f'{save_path}/replan{replan_idx}_call{n_calls}_agent{agent_name}_{timestamp}.json'
                json.dump(tosave, open(fname, 'w'))  

                num_responses[agent_name] += 1
                # strip all the repeated \n and blank spaces in response: 
                pruned_response = response.strip()
                # pruned_response = pruned_response.replace("\n", " ")
                agent_responses.append(
                    f"[{agent_name}]:\n{pruned_response}"
                    )
                usages.append(usage)
                n_calls += 1
                if 'EXECUTE' in response:
                    if replan_idx > 0 or all([v > 0 for v in num_responses.values()]):
                        dialog_done = True
                        break
 
                if self.debug_mode:
                    dialog_done = True
                    break
            
            if dialog_done:
                break
 
        # response = "\n".join(response.split("EXECUTE")[1:])
        # print(response)  
        return agent_name, response, agent_responses

    def query_once(self, system_prompt, user_prompt, max_query):
        response = None
        usage = None   
        print('======= system prompt ======= \n ', system_prompt)
        print('======= user prompt ======= \n ', user_prompt)

        if self.debug_mode: 
            response = "EXECUTE\n"
            for aname in self.robot_agent_names:
                action = input(f"Enter action for {aname}:\n")
                response += f"NAME {aname} ACTION {action}\n"
            return response, dict()


        for n in range(max_query):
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
                time.sleep(2)
            continue
        # breakpoint()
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
        self.latest_chat_history = []
