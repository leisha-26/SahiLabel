# Architecture

```
 Phone (installable web app)
   |  photo (shrunk), language
   v
 Amazon API Gateway (HTTP API, throttled)
   v
 AWS Lambda  (backend/lambda_function.py)
   |-- Amazon Bedrock (vision model)     READS the label into fields (any Indian script)
   |-- checker.py + rules.json (plain Python) JUDGES the fields: PASS / FAIL / NEEDS_REVIEW / RETAKE_PHOTO
   |-- Amazon Translate or Bedrock       plain-language result in the user's language
   |-- Amazon Polly                      speaks the result (Hindi, English)
   '-- Amazon DynamoDB                   saves the verdict only, auto-deleted after 30 days
 Amazon Amplify Hosting                  serves the app (HTTPS, needed for camera and install)
```

**The idea:** the AI only *reads*. Plain Python *decides*. So the same label always gets the same verdict, every item points to a rule, and accuracy can be measured. The AI never says "this is legal".

## Why each AWS service (one line each, for the Build Summary)
| Service | Job | Why this one |
|---|---|---|
| Amazon Bedrock | Reads label photos in any Indian script | Vision model with no server to run; it handles messy photos better than plain OCR |
| AWS Lambda | Runs the whole backend | Pay per use, no server, idle cost is zero |
| Amazon API Gateway | Public HTTPS door to Lambda, with throttling | Throttling protects the bill from abuse |
| Amazon DynamoDB | Saves the verdict for 30 days | Simple key lookup; built-in TTL deletes old items |
| Amazon Translate | Result and screen text in 9 more Indian languages | Cheap and consistent for the major languages |
| Amazon Polly | Speaks Hindi and Indian English | Natural voice, no device dependence |
| AWS Amplify Hosting | Serves the app over HTTPS | Camera and "install app" need HTTPS |

**Deliberately not added:** Textract (cannot read Indian-language text, and Bedrock already reads labels), S3 for photos (we do not store photos), Cognito or login (not needed), SageMaker, Step Functions, WAF. Add something only if it solves a problem you can name.

## Routes
| Route | Does | Needs the model? |
|---|---|---|
| `POST /check-image` | 1 to 3 photos, language, optional flags | Yes |
| `POST /recheck` | Re-judges an earlier reading after a yes/no answer (no photo) | No |
| `POST /check-text` | Browser-OCR fallback | No |
| `POST /translate` | Screen text for a language | Only for non-Translate languages |
| `POST /speak` | Text to MP3 (Hindi, English) | No |
| `GET /health`, `GET /languages` | Status, language list | No |

If Bedrock fails, `/check-image` returns **502 with `fallback: "browser-ocr"`** and the app reads the text on the phone instead.

## Settings (Lambda environment variables)
| Name | Meaning |
|---|---|
| `MODEL_ID` | **Required.** The model or inference-profile ID that worked in your Bedrock playground |
| `BEDROCK_REGION` | Region where that model works. Default: the Lambda's region |
| `TABLE_NAME` | DynamoDB table (partition key `checkId`, string). Empty = do not save |
| `TTL_DAYS` | Default 30. Turn on TTL for attribute `expiresAt` in the table |
| `ALLOWED_ORIGIN` | Your app's address. Default `*` (open) |
| `TRANSLATE_REGION`, `POLLY_REGION`, `POLLY_ENGINE` | Defaults: Lambda's region, `standard` |

## Permissions the Lambda role needs
`bedrock:InvokeModel` (and `bedrock:Converse` if your account lists it separately), `translate:TranslateText`, `polly:SynthesizeSpeech`, `dynamodb:PutItem` on the one table, plus the basic CloudWatch Logs permission. Nothing else. If you use a cross-region inference profile, the role also needs access to the models behind it.

## What was tested, and what was not
- **Tested here:** the rule engine and handler with mocked AWS calls (23 automated tests), and the app screens in a real headless browser with a mocked API (photo, result, language switch, follow-up question, right-to-left Urdu, no JavaScript errors).
- **Not tested here, because there was no AWS access:** real Bedrock reading, Translate, Polly (including whether the "Aditi" standard voice exists in your region), DynamoDB TTL, and audio playback on a real iPhone.
